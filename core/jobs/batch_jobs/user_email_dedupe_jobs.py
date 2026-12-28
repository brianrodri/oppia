# coding: utf-8
#
# Copyright 2026 The Oppia Authors. All Rights Reserved.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS-IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Jobs that repair emails that are linked to many users.

FirebaseServerSyncJob matches Firebase accounts to users by email, so it refuses
to change anything while an email is linked to many users. For each such email,
these jobs let one user keep it and replace the email of every other user with a
placeholder. get_email_conflict_rank() decides who keeps the email:

- Live users come before users marked as deleted, who can't sign in anyway.
- Active users (see FullUserWithEmail.is_active) come before inactive ones.
- Otherwise, the user with the most recent login comes first.

A user whose email is replaced keeps all of their data, but once
FirebaseServerSyncJob has run, nobody can sign in as them with the shared email.
Placeholders can't receive mail, so anything Oppia sends to one will bounce.

To undo a replacement, swap the emails of the two users that the job names: one
gets the shared email back, and the other gets the placeholder. If
FirebaseServerSyncJob has run since the replacement, run it again. The email
comes back with the capitalization of the user who kept it, because the job
doesn't record the original.

These jobs only read and write the datastore. They never call Firebase, and
never delete a user. Run them in maintenance mode, so that users can't change
while the job is running.

The following categories of users are left unchanged:

- Users who share an email that an active user would lose, or who are tied for
  keeping it, because a human should decide. These are reported as errors.
- Profiles (users whose UserAuthDetailsModel has a parent_user_id), because they
  share their parent's email by design, and FirebaseServerSyncJob skips them.
- Users without an email, because they have nothing to share.
"""

from __future__ import annotations

import dataclasses
import datetime
from collections import abc

from core.jobs import base_jobs, job_utils
from core.jobs.io import ndb_io
from core.jobs.transforms import (
    job_result_transforms,
    user_reference_transforms,
)
from core.jobs.types import job_run_result
from core.platform import models

import apache_beam as beam
from typing import NamedTuple, TypedDict

MYPY = False
if MYPY:  # pragma: no cover
    from mypy_imports import (
        auth_models,
        datastore_services,
        email_models,
        user_models,
    )

auth_models, email_models, user_models = models.Registry.import_models(
    [models.Names.AUTH, models.Names.EMAIL, models.Names.USER]
)

datastore_services = models.Registry.import_datastore_services()

# Models that Oppia creates for users who have done nothing but sign up. Each
# comment names what writes the model for such users.
#
# NOTE: Leaving a model out of this set makes users who have it look active, so
# they are reported instead of changed. Adding a model that records activity
# makes that activity invisible, so only add models that idle users have too.
_SIGNUP_MODELS = frozenset(
    {
        # Written by user_services.create_new_user().
        auth_models.UserAuthDetailsModel,
        # Written by user_services.create_new_user().
        auth_models.UserIdByFirebaseAuthIdModel,
        # Maps legacy GAE IDs to user IDs. Nothing writes it anymore, so it only
        # shows that the account is old.
        auth_models.UserIdentifiersModel,
        # Written by email_manager.send_post_signup_email(), which SignupHandler
        # calls.
        email_models.SentEmailModel,
        # Written, empty, by user_services.create_new_user(). The commits it
        # summarizes have models of their own.
        user_models.UserContributionsModel,
        # Written by user_services.update_email_preferences(), which
        # SignupHandler calls.
        user_models.UserEmailPreferencesModel,
        # Written by user_services.create_new_user().
        user_models.UserSettingsModel,
        # Written for every user by CreateUserStatsModel in
        # user_stats_computation_jobs.
        user_models.UserStatsModel,
    }
)

# The following tags carry the outcome for the users of one email, which the job
# outputs.

# NOTE: FromTaggedOutputs prints the values of _OUTPUT_OK and _OUTPUT_ERR.

# Tags the number 1, for a user who keeps their email.
_OUTPUT_OK = 'OK'
# Tags a message about users whose shared email is left unchanged.
_OUTPUT_ERR = 'ERR'
# Tags a message about a user whose email is replaced.
_OUTPUT_REPLACED_EMAIL = 'OUTPUT_REPLACED_EMAIL'
# Tags the new UserSettingsModel of a user whose email is replaced.
_OUTPUT_PUT = 'OUTPUT_PUT'

# NOTE: The ".invalid" domain is reserved, so nobody can own these addresses.
# See https://datatracker.ietf.org/doc/html/rfc2606#section-2.
_PLACEHOLDER_EMAIL_DOMAIN = 'duplicate.invalid'

# Sorts before every real login time.
_NEVER_LOGGED_IN = datetime.datetime.min.replace(tzinfo=datetime.timezone.utc)


class EmailConflictRank(NamedTuple):
    """Ranks users who share an email. The highest rank keeps the email.

    Ranks are compared field by field, in order, so a field only matters when
    all of the fields before it are equal. Equal ranks are reported as errors.
    """

    # Whether the user is not marked as deleted. True beats False.
    is_live: bool
    # Whether the user has activity to lose. This comes before the login time
    # because someone whose Firebase account stops pointing to their user is
    # signed up as a new user, who then has the most recent login.
    is_active: bool
    # When the user last logged in. The most recent login wins.
    last_logged_in: datetime.datetime


class UserAuthAndSettingsModels(TypedDict):
    """The models that CoGroupByKey grouped under one user ID.

    NOTE: Each model's ID is the user ID, so there is at most one of each kind.
    """

    auth: abc.Iterable[auth_models.UserAuthDetailsModel]
    settings: abc.Iterable[user_models.UserSettingsModel]


@dataclasses.dataclass(frozen=True)
class FullUserWithEmail:
    """A full user (that is, not a profile) who has an email.

    Attributes:
        settings_model: UserSettingsModel. The user's settings model.
        is_active: bool. Whether the user is live and has done anything besides
            sign up: any model that isn't in _SIGNUP_MODELS refers to them. The
            activity of deleted users doesn't count, because it will be wiped
            out. Only filled in for users who share an email, because it costs
            a query per kind of model.
    """

    settings_model: user_models.UserSettingsModel
    is_active: bool = False

    @property
    def user_id(self) -> str:
        """The ID of the user."""
        return self.settings_model.id

    @property
    def is_live(self) -> bool:
        """Whether the user is not marked as deleted."""
        return not self.settings_model.deleted


def get_email_conflict_rank(
    user: FullUserWithEmail,
) -> EmailConflictRank:
    """Returns the rank that decides which user keeps a shared email.

    To change the decision, change the fields of EmailConflictRank and fill them
    in here.

    Args:
        user: FullUserWithEmail. The user to rank.

    Returns:
        EmailConflictRank. The user's rank.
    """
    return EmailConflictRank(
        is_live=user.is_live,
        is_active=user.is_active,
        last_logged_in=user.settings_model.last_logged_in or _NEVER_LOGGED_IN,
    )


class RepairEmailsLinkedToManyUsersJobBase(base_jobs.JobBase):
    """Repairs emails that are linked to many users.

    After a run with DRY_RUN=False that outputs no errors, no email is linked to
    more than one user, ignoring case. Profiles and users without an email are
    excluded (see the module docstring).

    This is not guaranteed to last, because nothing enforces that emails are
    unique: user_services.create_new_user() doesn't check whether another user
    already has the email. The job can be rerun safely; it only changes users
    who share an email at the time.

    The job outputs:
        OK: <n>: The number of users who keep their email, whether it was
            already unique or they won it from the users who shared it.
        ERR: <message> (stderr): One line per shared email that was left
            unchanged, with the IDs of the users who share it.
        REPLACED EMAIL <message> / WOULD REPLACE EMAIL <message>: One line per
            user whose email was replaced.

    Every full user with an email is in exactly one of these. The output never
    includes emails.

    Attributes:
        DRY_RUN: bool. Whether to only report the changes without saving them.
    """

    DRY_RUN = True

    def run(self) -> beam.PCollection[job_run_result.JobRunResult]:
        keyed_auth_models = (
            self.pipeline
            | 'Get auth models'
            >> ndb_io.GetModels(
                auth_models.UserAuthDetailsModel.get_all(include_deleted=True)
            )
            | 'Key auth models' >> beam.Map(lambda m: (m.id, m))
        )
        keyed_settings_models = (
            self.pipeline
            | 'Get settings models'
            >> ndb_io.GetModels(
                user_models.UserSettingsModel.get_all(include_deleted=True)
            )
            | 'Key settings models' >> beam.Map(lambda m: (m.id, m))
        )

        users_by_email = (
            {'auth': keyed_auth_models, 'settings': keyed_settings_models}
            | 'Group models by user' >> beam.CoGroupByKey()
            | 'Get full users with emails'
            >> beam.FlatMapTuple(_yield_full_user_with_email)
            # NOTE: Firebase ignores case, so emails that differ only by case
            # are duplicates.
            | 'Group users by lowercase email'
            >> beam.GroupBy(lambda user: user.settings_model.email.lower())
        )

        active_user_ids = (
            users_by_email
            | 'Get live users who share an email'
            >> beam.FlatMapTuple(_yield_live_user_ids_sharing_email)
            | 'Get active user IDs'
            >> user_reference_transforms.KeepUsersReferencedBySomeModel(
                excluded_model_classes=_SIGNUP_MODELS
            )
            | 'Collect active user IDs' >> beam.combiners.ToSet()
        )

        outcomes_by_tag = users_by_email | 'Resolve email conflicts' >> (
            beam.FlatMapTuple(
                _resolve_email_conflict,
                all_active_user_ids=beam.pvalue.AsSingleton(active_user_ids),
            ).with_outputs(
                _OUTPUT_OK, _OUTPUT_ERR, _OUTPUT_REPLACED_EMAIL, _OUTPUT_PUT
            )
        )

        replaced_emails = outcomes_by_tag[_OUTPUT_REPLACED_EMAIL]
        if self.DRY_RUN:
            prefix = 'WOULD REPLACE EMAIL'
        else:
            prefix = 'REPLACED EMAIL'
            replaced_emails |= 'Wait on puts' >> beam.WaitOn(
                outcomes_by_tag[_OUTPUT_PUT] | ndb_io.PutModels()
            )

        return (
            outcomes_by_tag
            | 'Format oks and errs'
            >> job_result_transforms.FromTaggedOutputs(_OUTPUT_OK, _OUTPUT_ERR),
            replaced_emails
            | 'Format replaced emails'
            >> beam.Map(lambda msg: f'{prefix} {msg}')
            | 'Replaced emails to stdout'
            >> beam.Map(job_run_result.JobRunResult.as_stdout),
        ) | 'Flatten outputs' >> beam.Flatten()


class AuditEmailsLinkedToManyUsersJob(RepairEmailsLinkedToManyUsersJobBase):
    """Reports the changes without saving them."""

    DRY_RUN = True


class RepairEmailsLinkedToManyUsersJob(RepairEmailsLinkedToManyUsersJobBase):
    """Saves the changes to the datastore."""

    DRY_RUN = False


def _yield_full_user_with_email(
    _: str, group_dict: UserAuthAndSettingsModels
) -> abc.Iterator[FullUserWithEmail]:
    """Yields the user, unless they are a profile or have no email.

    Args:
        _: str. The ID of the user.
        group_dict: UserAuthAndSettingsModels. The user's models, grouped by
            kind.

    Yields:
        FullUserWithEmail. The user.
    """
    auth_model = next(iter(group_dict['auth']), None)
    settings_model = next(iter(group_dict['settings']), None)
    if auth_model is not None and auth_model.parent_user_id:
        return
    if settings_model is None or not settings_model.email:
        return
    yield FullUserWithEmail(settings_model)


def _yield_live_user_ids_sharing_email(
    _: str, users: abc.Iterable[FullUserWithEmail]
) -> abc.Iterator[str]:
    """Yields the IDs of the live users, if more than one user has the email.

    Args:
        _: str. The lowercase email.
        users: iterable(FullUserWithEmail). Every user with the email.

    Yields:
        str. The ID of a live user who shares the email.
    """
    user_list = list(users)
    if len(user_list) > 1:
        yield from (user.user_id for user in user_list if user.is_live)


def _resolve_email_conflict(
    _: str,
    users: abc.Iterable[FullUserWithEmail],
    # NOTE: FlatMapTuple needs side inputs to have defaults. SideInputParam
    # raises an error if the side input is missing.
    all_active_user_ids: abc.Set[str] = beam.DoFn.SideInputParam,
) -> abc.Iterator[beam.TaggedOutput]:
    """Tags the changes that leave the email with only one of its users.

    Args:
        _: str. The lowercase email.
        users: iterable(FullUserWithEmail). Every user with the email.
        all_active_user_ids: set(str). The IDs of the active users among all
            users who share an email.

    Yields:
        TaggedOutput. _OUTPUT_ERR with a message if an active user would lose
        the email, or if users are tied for keeping it. Otherwise, _OUTPUT_OK
        with 1 for the user who keeps the email, and _OUTPUT_REPLACED_EMAIL with
        a message and _OUTPUT_PUT with a new model for each other user.
    """
    user_list = [
        dataclasses.replace(user, is_active=user.user_id in all_active_user_ids)
        for user in users
    ]
    if len(user_list) == 1:
        yield beam.TaggedOutput(_OUTPUT_OK, 1)
        return

    keeper, *others = sorted(
        user_list, key=get_email_conflict_rank, reverse=True
    )
    user_ids = sorted(user.user_id for user in user_list)

    if any(user.is_active for user in others):
        active_user_ids = sorted(u.user_id for u in user_list if u.is_active)
        yield beam.TaggedOutput(
            _OUTPUT_ERR,
            f'Users({user_ids=}) share an email, but '
            f'Users({active_user_ids=}) have activity to lose',
        )
    elif get_email_conflict_rank(keeper) == get_email_conflict_rank(others[0]):
        yield beam.TaggedOutput(
            _OUTPUT_ERR,
            f'Users({user_ids=}) share an email, but are tied for keeping it',
        )
    else:
        keeper_id = keeper.user_id
        yield beam.TaggedOutput(_OUTPUT_OK, 1)
        for user in others:
            user_id = user.user_id
            yield beam.TaggedOutput(
                _OUTPUT_REPLACED_EMAIL,
                f'of User({user_id=}) because User({keeper_id=}) keeps it',
            )
            yield beam.TaggedOutput(
                _OUTPUT_PUT, _replace_email(user.settings_model)
            )


def _replace_email(
    settings_model: user_models.UserSettingsModel,
) -> user_models.UserSettingsModel:
    """Returns a copy of the model with a placeholder email."""
    with datastore_services.get_ndb_context():
        model = job_utils.clone_model(
            settings_model,
            email=f'{settings_model.id}@{_PLACEHOLDER_EMAIL_DOMAIN}',
        )
        model.update_timestamps()
    return model
