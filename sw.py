from splitwise import Splitwise
from splitwise.exception import SplitwiseException, SplitwiseNotFoundException
from splitwise.expense import Expense
from splitwise.user import ExpenseUser
import os
import logging
import time
from datetime import datetime
from decimal import Decimal, ROUND_HALF_UP

import requests

from utils import construct_memo_swid_tag, extract_ynab_markers, setup_environment_vars

# https://github.com/namaggarwal/splitwise

# Retry policy for Splitwise reads. The hourly timer is the real retry loop;
# these only absorb a single blip (TLS handshake stall, gateway 5xx) so it
# doesn't fail the whole run. Kept deliberately small to stay polite to
# Splitwise's rate limiting:
# - at most SPLITWISE_ATTEMPTS tries per call, with real backoff between them;
# - a per-run retry budget so a struggling API can't cascade into dozens of
#   retries across pages/groups;
# - 429 honours Retry-After, but gives up rather than waiting past the cap;
# - other 4xx (auth, bad request, not found) are never retried.
SPLITWISE_ATTEMPTS = 3
SPLITWISE_BACKOFF_SECONDS = (10, 30)
SPLITWISE_RETRY_BUDGET = 4
SPLITWISE_MAX_RETRY_AFTER_SECONDS = 60


def _splitwise_http_status(exc):
    # splitwise 3.0.0 stores http_status as a 1-tuple (trailing comma in
    # SplitwiseException.__init__), so unwrap it.
    status = getattr(exc, "http_status", None)
    if isinstance(status, tuple):
        status = status[0] if status else None
    return status


def _retry_after_seconds(exc):
    headers = getattr(exc, "http_headers", None) or {}
    try:
        return float(headers.get("Retry-After"))
    except (TypeError, ValueError):
        return None


def get_user_first_and_last_name_as_id(user) -> str:
    """
    Only for use when the user has no first or last name.
    Return the user name as a string with the user ID.
    """
    user_first_name = user.getFirstName() if user.getFirstName() else ''
    user_last_name = user.getLastName() if user.getLastName() else ''
    assert not user_first_name and not user_last_name
    assert user.getId() is not None, "User ID should not be None"
    return f"User #{str(user.getId())}"

def get_user_first_and_last_name(user) -> str:
    """
    Get the first and last name of a Splitwise user.
    If the user has no first or last name, return the user ID.
    """
    user_first_name = user.getFirstName() if user.getFirstName() else ''
    user_last_name = user.getLastName() if user.getLastName() else ''
    if not user_first_name and not user_last_name:
        return get_user_first_and_last_name_as_id(user)
    elif not user_last_name:
        return user_first_name
    return " ".join([user_first_name, user_last_name])

def get_user_first_and_last_name_with_id(user) -> str:
    """
    Get the first and last name of a Splitwise user with their ID.
    """
    assert user.getId() is not None, "User ID should not be None"
    if not user.getFirstName():
        return get_user_first_and_last_name_as_id(user)
    user_first_and_last_name = get_user_first_and_last_name(user)
    return f"{user_first_and_last_name} - {user.getId()}"


class SW():
    def __init__(self, consumer_key, consumer_secret, api_key) -> None:
        # Initialize the Splitwise object with the API key
        self.sw = Splitwise(consumer_key, consumer_secret, api_key=api_key)

        self.limit = 50
        self.logger = logging.getLogger(__name__)
        self._sleep = time.sleep
        self._retry_budget = SPLITWISE_RETRY_BUDGET
        current_user = self._call_splitwise("getCurrentUser", self.sw.getCurrentUser)
        self.current_user = get_user_first_and_last_name_with_id(current_user)
        self.current_user_id = current_user.getId()
        # Cache group_id -> group name for the life of the run. _expense_group_name
        # is called twice per expense (debt-consolidation check + dict build), so a
        # run over N expenses would otherwise issue ~2N getGroup round-trips to
        # resolve a handful of distinct groups -- every one an uncached, unretried
        # chance to draw a slow Splitwise handshake and abort the run.
        self._group_name_cache = {}

    def get_friends(self):
        friends_fullnames = []
        friends_ids = []
        for friend in self.sw.getFriends():
            id = friend.getId()
            full_name = get_user_first_and_last_name(friend)
            friends_fullnames.append(full_name)
            friends_ids.append(id)
        return friends_fullnames, friends_ids

    def _expense_involves_current_user(self, expense) -> bool:
        """
        Check if the expense involves the current user.
        Args:
            expense (Expense): The Splitwise Expense object.
        Returns:
            bool: True if the current user is involved in the expense, False otherwise.
        """
        users = expense.getUsers()
        for user in users:
            user_first_last_name_id = get_user_first_and_last_name_with_id(user)
            if user_first_last_name_id == self.current_user:
                return True
        return False

    def _is_debt_consolidation_expense(self, expense) -> bool:
        """
        Process an expense and determine if it is classified as debt consolidation.

        Debt consolidation expenses may warrant special handling because they require consistency
        with additional expenses.

        At one time we preferred to skip these expenses. This was due to the fact that we also
        skipped payment expenses.

        Now we prefer to handle both payment and debt consolidation expenses, and this results in
        a balanced ledger.

        Debt consolidation expenses have a debt_consolidation creation_method and they do not have a group name.
        """
        return expense.creation_method == 'debt_consolidation' and not self._expense_group_name(expense)

    def _current_user_paid(self, expense) -> bool:
        """
        Check if the current user paid for the expense.
        Args:
            expense (Expense): The Splitwise Expense object.
        Returns:
            bool: True if the current user paid, False otherwise.
        """
        users = expense.getUsers()

        # TODO(carden): How do I handle if there are no users in the expense?
        for user in users:
            user_first_last_name_id = get_user_first_and_last_name_with_id(user)
            if (float(user.getPaidShare()) == float(expense.getCost())
                and user_first_last_name_id == self.current_user):
                return True
        return False

    def _expense_group_name(self, expense) -> str:
        group_id = expense.getGroupId()
        if group_id is None or int(group_id) <= 0:
            return ''
        group_id = int(group_id)
        if group_id not in self._group_name_cache:
            self._group_name_cache[group_id] = self._fetch_group_name(group_id)
        return self._group_name_cache[group_id]

    def _fetch_group_name(self, group_id) -> str:
        return self._call_splitwise(
            f"getGroup({group_id})",
            lambda: self.sw.getGroup(id=group_id).getName(),
        )

    def _retry_delay(self, exc, attempt):
        """Seconds to wait before retrying after exc, or None if not retryable.

        sw SDK calls build their own Session with no timeout; main.py's
        install_default_http_timeout() makes a stall fail fast as
        requests.Timeout, which lands here.
        """
        if isinstance(exc, (requests.Timeout, requests.ConnectionError)):
            return SPLITWISE_BACKOFF_SECONDS[attempt]
        if isinstance(exc, SplitwiseException):
            status = _splitwise_http_status(exc)
            if status == 429:
                retry_after = _retry_after_seconds(exc)
                if retry_after is None:
                    return SPLITWISE_BACKOFF_SECONDS[attempt]
                if retry_after > SPLITWISE_MAX_RETRY_AFTER_SECONDS:
                    return None
                return retry_after
            if status is not None and 500 <= status < 600:
                return SPLITWISE_BACKOFF_SECONDS[attempt]
        return None

    def _call_splitwise(self, label, fn):
        """Call fn(), retrying transient Splitwise failures per the policy above."""
        for attempt in range(SPLITWISE_ATTEMPTS):
            try:
                return fn()
            except (requests.Timeout, requests.ConnectionError, SplitwiseException) as exc:
                status = _splitwise_http_status(exc)
                delay = self._retry_delay(exc, attempt) if attempt + 1 < SPLITWISE_ATTEMPTS else None
                if delay is not None and self._retry_budget <= 0:
                    self.logger.warning("Splitwise retry budget exhausted for this run.")
                    delay = None
                self.logger.warning(
                    "Splitwise %s failed (%s, http_status=%s), attempt %d/%d%s",
                    label, exc.__class__.__name__, status, attempt + 1, SPLITWISE_ATTEMPTS,
                    f"; retrying in {delay:g}s" if delay is not None else "; giving up",
                )
                if delay is None:
                    raise
                self._retry_budget -= 1
                self._sleep(delay)

    def get_expenses(self, dated_before=None, dated_after=None, use_update: bool=False):
        def _fetch_expenses(offset: int=0):
            # get all expenses between 2 dates
            kwargs = dict(
                    limit=self.limit,
                    offset=offset,
            )
            if use_update:
                self.logger.info("Using updated_at instead of expense date for finding expenses.")
                kwargs['updated_after'] = dated_after
                if dated_before is not None:
                    kwargs['updated_before'] = dated_before
            else:
                kwargs['dated_after'] = dated_after
                if dated_before is not None:
                    kwargs['dated_before'] = dated_before
            return self._call_splitwise(
                f"getExpenses(offset={offset})",
                lambda: self.sw.getExpenses(**kwargs),
            )
        cur_offset = 0
        cur_expenses = _fetch_expenses()
        while cur_expenses:
            for expense in cur_expenses:
                # Make sure the expenses we process involve the current user in some way.
                # This will hold true for payments, debt consolidation, and regular expenses.
                if not self._expense_involves_current_user(expense):
                    self.logger.info(f"Skipping expense as it does not involve the current user.")
                    continue

                # How do I treat "payments"?
                # If expense is a payment, then it is used to settle a balance.
                # Ex: User pays with Venmo and not splitwise pay.
                # Cost for these payments is POSITIVE. The reason is that the payment shifts
                # the splitwise balance to the payment method. Think of it like a transfer.
                # Thus, we do not need special handling of the payment.
                # NOTE: perhaps some exception is here when settle up is used. May need to debug this in the future.
                if expense.payment:
                    # Useful to debug locally. Uncomment in that circumstance.
                    # Commented out so expense details don't show in prod logs.
                    # self.logger.info(f"Found payment: {expense.getDate()}: {expense.getCost()}, {expense.getDescription()}")
                    # continue
                    self.logger.info("Found payment expense, processing normally.")
                    # TODO(carden): Make sure we only log payments that involve the current user.

                # Convert Splitwise Expense object to dict for consistent handling
                expense_dict = {
                    'id': expense.getId(),
                    'description': expense.getDescription(),
                    'cost': float(expense.getCost()),
                    'date': expense.getDate(),
                    'deleted_time': expense.getDeletedAt(),
                    'updated_time': expense.getUpdatedAt(),
                    'group_name': self._expense_group_name(expense),  # This will be None for non-group expenses
                }

                # Add SWID tag to expense
                expense_dict['swid'] = construct_memo_swid_tag(expense_dict['id'], expense_dict['updated_time'])

                if expense_dict['date'] is None:
                    self.logger.warning(
                        f"Expense missing date field: ID={expense_dict['id']}, "
                        f"description={expense_dict['description']}, "
                        f"cost={expense_dict['cost']}, "
                        f"updated_time={expense_dict['updated_time']}"
                    )
                    # Should I skip here or use updated time instead?
                    continue

                # Calculate what current user paid and is owed
                users = expense.getUsers()
                expense_dict['users'] = []
                expense_dict['owed'] = 0

                expense_dict['current_user_paid'] = self._current_user_paid(expense)

                # Determine debt consolidation expense and handle it.
                # When splitwise logs a debt consolidation expense, it logs the sum of debt consolidation as one, but
                # then also logs individual debt consolidation for each group. We handle this by only keeping group wise
                # debt consolidation expenses.
                if self._is_debt_consolidation_expense(expense):
                    self.logger.info(f"Found debt consolidation expense: {expense.getDate()}: {expense.getDescription()} and deferring to other debt consolidation expenses within individual budgets.")
                    # Process debt consolidation expenses normally as they are needed to interact with payment expenses.
                    # Previously, we skipped these, but it was only necessary because we also skipped payment expenses.
                    # continue
                    # TODO(carden): Make sure we only involve debt consolidation expenses with the current user.
                    pass
                what_other_users_paid = 0.0
                for user in users:
                    user_first_last_name_id = get_user_first_and_last_name_with_id(user)

                    # TODO(carden): Can I just do "if user.getId() == self.current_user_id"?
                    if user_first_last_name_id == self.current_user:
                        # When a user split expenses with others, the user paid the full amount and they "owe" the amount
                        # they actually were supposed to pay.
                        paid = float(user.getOwedShare())
                        # In the event that the transaction is a "payment" made by the user, owed will be a positive value, since you
                        # are settling the splitwise balance and it must be inverted. This is like the user is being
                        # paid, however, no one is actually paying. It's just a transaction to represent the transfer.
                        # NOTE: if someone else made the payment, this case is completely inverted.
                        # Otherwise, in the typical case, "owed" is likely zero, since the user paid.
                        # If the user is getting paid by someone else in the transaction, owed will again be positive.
                        expense_dict['owed'] = expense_dict['cost'] - paid
                        expense_dict['date'] = expense.getDate()
                        expense_dict['created_time'] = expense.getCreatedAt()
                        expense_dict['updated_time'] = expense.getUpdatedAt()
                        expense_dict['deleted_time'] = expense.getDeletedAt()
                    else:       # get user names other than current_user
                        # If the user paid the expense cost, then they are owed.
                        # Track what other users owe the current user in the "users" value.
                        expense_dict['users'].append(get_user_first_and_last_name(user))
                        what_other_users_paid += float(user.getOwedShare())
                expense_dict["what_other_users_paid"] = what_other_users_paid
                yield expense_dict

            cur_offset += self.limit
            cur_expenses = _fetch_expenses(offset=cur_offset)
        return None
    
    def get_ynab_marker_expense_ids(self, dated_after, dated_before=None) -> dict:
        """Map YNAB transaction id -> Splitwise expense id for every non-deleted
        expense whose `details` carries a `ynab:<transaction id>` marker.

        Pages through getExpenses via the retrying _call_splitwise wrapper.
        Used by the flag-driven YNAB -> Splitwise path to avoid creating a
        second expense for a transaction it already handled.
        """
        marker_map = {}
        offset = 0
        while True:
            kwargs = dict(limit=self.limit, offset=offset, dated_after=dated_after)
            if dated_before is not None:
                kwargs['dated_before'] = dated_before
            page = self._call_splitwise(
                f"getExpenses(offset={offset})",
                lambda: self.sw.getExpenses(**kwargs),
            )
            if not page:
                break
            for expense in page:
                if expense.getDeletedAt():
                    continue
                for transaction_id in extract_ynab_markers(expense.getDetails()):
                    marker_map.setdefault(transaction_id, expense.getId())
            offset += self.limit
        return marker_map

    def get_expense(self, expense_id):
        """Fetch one expense by id (retried). Returns None if Splitwise says 404."""
        try:
            return self._call_splitwise(
                f"getExpense({expense_id})",
                lambda: self.sw.getExpense(int(expense_id)),
            )
        except SplitwiseNotFoundException:
            return None

    @staticmethod
    def expense_shares_cents(expense):
        """Return (cost_cents, {user_id: (paid_cents, owed_cents)}) for an SDK Expense."""
        def cents(value):
            return int((Decimal(str(value or "0")) * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
        users = {}
        for user in expense.getUsers() or []:
            users[int(user.getId())] = (cents(user.getPaidShare()), cents(user.getOwedShare()))
        return cents(expense.getCost()), users

    def update_expense(self, expense_id, expense):
        """Update an existing expense in place (NOT retried). Same dict shape
        as create_expense; Splitwise replaces the users list with the one sent."""
        e = Expense()
        e.setId(int(expense_id))
        e.setCost(expense['cost'])
        e.setDate(expense['date'])
        e.setDescription(expense['description'])
        if expense.get('details'):
            e.setDetails(expense['details'])
        if expense.get('currency_code'):
            e.setCurrencyCode(expense['currency_code'])
        users = []
        for user in expense['users']:
            u = ExpenseUser()
            u.setId(user['id'])
            u.setPaidShare(user['paid'])
            u.setOwedShare(user['owed'])
            users.append(u)
        e.setUsers(users)
        return self.sw.updateExpense(e)

    def create_expense(self, expense):
        """Create a Splitwise expense. NOT retried: a create is not idempotent.

        Optional keys: 'details' (free-text notes) and 'group_id' (0 = no group).
        """
        e = Expense()
        e.setCost(expense['cost'])
        e.setDate(expense['date'])
        e.setDescription(expense['description'])
        if expense.get('details'):
            e.setDetails(expense['details'])
        if expense.get('currency_code'):
            e.setCurrencyCode(expense['currency_code'])
        if 'group_id' in expense:
            e.setGroupId(expense['group_id'])

        users = []
        for user in expense['users']:
            u = ExpenseUser()
            u.setId(user['id'])
            u.setPaidShare(user['paid'])
            u.setOwedShare(user['owed'])

            users.append(u)

        e.setUsers(users)
        expense, errors = self.sw.createExpense(e)
        if errors:
            print(errors.getErrors())
        return expense, errors


if __name__ == "__main__":
    # load environment variables from yaml file (locally)
    setup_environment_vars()
    
    # splitwise creds
    consumer_key = os.environ.get('sw_consumer_key')
    consumer_secret = os.environ.get('sw_consumer_secret')
    api_key = os.environ.get('sw_api_key')

    a = SW(consumer_key, consumer_secret, api_key)
    # e = a.get_expenses(dated_after="2023-11-29", dated_before="2023-12-01")
    
    a.create_expense()
    # a.get_friends()
