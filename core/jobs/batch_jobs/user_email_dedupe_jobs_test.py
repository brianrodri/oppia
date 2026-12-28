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

"""Unit tests for jobs.batch_jobs.user_email_dedupe_jobs."""

from __future__ import annotations

import datetime

from core import feconf
from core.domain import user_services
from core.jobs import job_test_utils
from core.jobs.batch_jobs import user_email_dedupe_jobs
from core.jobs.types import job_run_result
from core.platform import models

MYPY = False
if MYPY:  # pragma: no cover
    from mypy_imports import (
        auth_models,
        email_models,
        exp_models,
        skill_models,
        suggestion_models,
        topic_models,
        user_models,
    )

(
    auth_models,
    email_models,
    exp_models,
    skill_models,
    suggestion_models,
    topic_models,
    user_models,
) = models.Registry.import_models(
    [
        models.Names.AUTH,
        models.Names.EMAIL,
        models.Names.EXPLORATION,
        models.Names.SKILL,
        models.Names.SUGGESTION,
        models.Names.TOPIC,
        models.Names.USER,
    ]
)

OLDER = datetime.datetime(2025, 1, 1, tzinfo=datetime.timezone.utc)
NEWER = datetime.datetime(2026, 1, 1, tzinfo=datetime.timezone.utc)


def stdout(message: str) -> job_run_result.JobRunResult:
    """Returns a job result with the given stdout."""
    return job_run_result.JobRunResult.as_stdout(message)


def stderr(message: str) -> job_run_result.JobRunResult:
    """Returns a job result with the given stderr."""
    return job_run_result.JobRunResult.as_stderr(message)


class EmailConflictJobTestBase(job_test_utils.JobTestBase):
    """Shared helpers for the dedupe job tests."""

    def put_user(
        self,
        user_id: str,
        email: str,
        last_logged_in: datetime.datetime | None = None,
        deleted: bool = False,
    ) -> None:
        """Writes the UserSettingsModel of a user."""
        self.put_multi(
            [
                self.create_model(
                    user_models.UserSettingsModel,
                    id=user_id,
                    email=email,
                    last_logged_in=last_logged_in,
                    deleted=deleted,
                )
            ]
        )

    def put_activity(self, user_id: str) -> None:
        """Writes a model that shows the user has completed a lesson."""
        self.put_multi(
            [
                self.create_model(
                    user_models.CompletedActivitiesModel,
                    id=user_id,
                    exploration_ids=['exp_1'],
                )
            ]
        )

    def assert_email(self, user_id: str, email: str) -> None:
        """Asserts that the user has the given email."""
        model = user_models.UserSettingsModel.get_by_id(user_id)
        self.assertEqual(model.email, email)


class RepairEmailsLinkedToManyUsersJobTests(EmailConflictJobTestBase):
    JOB_CLASS = user_email_dedupe_jobs.RepairEmailsLinkedToManyUsersJob

    def test_empty_storage_reports_zero_ok_users(self) -> None:
        self.assert_job_output_is_empty()

    def test_users_with_unique_emails_are_ok(self) -> None:
        self.put_user('uid_a', 'a@x.com')
        self.put_user('uid_b', 'b@x.com')

        self.assert_job_output_is([stdout('OK: 2')])
        self.assert_email('uid_a', 'a@x.com')
        self.assert_email('uid_b', 'b@x.com')

    def test_most_recently_logged_in_user_keeps_email(self) -> None:
        self.put_user('uid_a', 'x@x.com', last_logged_in=OLDER)
        self.put_user('uid_b', 'x@x.com', last_logged_in=NEWER)

        self.assert_job_output_is(
            [
                stdout('OK: 1'),
                stdout(
                    'REPLACED EMAIL of User(user_id=\'uid_a\') because '
                    'User(keeper_id=\'uid_b\') keeps it'
                ),
            ]
        )
        self.assert_email('uid_a', 'uid_a@duplicate.invalid')
        self.assert_email('uid_b', 'x@x.com')

    def test_only_active_user_keeps_email_despite_older_login(self) -> None:
        self.put_user('uid_a', 'x@x.com', last_logged_in=OLDER)
        self.put_user('uid_b', 'x@x.com', last_logged_in=NEWER)
        self.put_user('uid_c', 'x@x.com', last_logged_in=NEWER)
        self.put_activity('uid_a')

        self.assert_job_output_is(
            [
                stdout('OK: 1'),
                stdout(
                    'REPLACED EMAIL of User(user_id=\'uid_b\') because '
                    'User(keeper_id=\'uid_a\') keeps it'
                ),
                stdout(
                    'REPLACED EMAIL of User(user_id=\'uid_c\') because '
                    'User(keeper_id=\'uid_a\') keeps it'
                ),
            ]
        )
        self.assert_email('uid_a', 'x@x.com')
        self.assert_email('uid_b', 'uid_b@duplicate.invalid')
        self.assert_email('uid_c', 'uid_c@duplicate.invalid')

    def test_users_who_are_all_active_are_reported(self) -> None:
        self.put_user('uid_a', 'x@x.com', last_logged_in=OLDER)
        self.put_user('uid_b', 'x@x.com', last_logged_in=NEWER)
        self.put_user('uid_c', 'x@x.com')
        self.put_activity('uid_a')
        self.put_activity('uid_b')

        self.assert_job_output_is(
            [
                stderr(
                    'ERR: Users(user_ids=[\'uid_a\', \'uid_b\', \'uid_c\']) '
                    'share an email, but '
                    'Users(active_user_ids=[\'uid_a\', \'uid_b\']) have '
                    'activity to lose'
                ),
            ]
        )
        self.assert_email('uid_a', 'x@x.com')
        self.assert_email('uid_b', 'x@x.com')
        self.assert_email('uid_c', 'x@x.com')

    def test_activity_includes_creating_contributing_and_learning(self) -> None:
        commit_properties = {
            'commit_type': 'edit',
            'commit_cmds': [],
            'post_commit_status': 'public',
        }
        activity_models = {
            'exploration': self.create_model(
                exp_models.ExplorationCommitLogEntryModel,
                id='exp_commit',
                user_id='uid_exploration',
                exploration_id='exp_1',
                **commit_properties,
            ),
            'topic': self.create_model(
                topic_models.TopicCommitLogEntryModel,
                id='topic_commit',
                user_id='uid_topic',
                topic_id='topic_1',
                **commit_properties,
            ),
            'skill': self.create_model(
                skill_models.SkillCommitLogEntryModel,
                id='skill_commit',
                user_id='uid_skill',
                skill_id='skill_1',
                **commit_properties,
            ),
            'translation': self.create_model(
                suggestion_models.GeneralSuggestionModel,
                id='suggestion',
                author_id='uid_translation',
                suggestion_type=feconf.SUGGESTION_TYPE_TRANSLATE_CONTENT,
                target_type=feconf.ENTITY_TYPE_EXPLORATION,
                target_id='exp_1',
                target_version_at_submission=1,
                status=suggestion_models.STATUS_IN_REVIEW,
                change_cmd={},
                score_category='translation.Algebra',
            ),
            'learner': self.create_model(
                user_models.ExplorationUserDataModel,
                id='uid_learner.exp_1',
                user_id='uid_learner',
                exploration_id='exp_1',
            ),
        }
        self.put_multi(list(activity_models.values()))
        for kind in activity_models:
            self.put_user(f'uid_{kind}', f'{kind}@x.com')
            self.put_user(
                f'uid_{kind}_dup', f'{kind}@x.com', last_logged_in=NEWER
            )

        self.run_job_and_ignore_output()

        for kind in activity_models:
            self.assert_email(f'uid_{kind}', f'{kind}@x.com')

    def test_models_that_users_get_without_acting_are_not_activity(
        self,
    ) -> None:
        user_id = user_services.create_new_user('auth_id', 'x@x.com').user_id
        user_services.update_email_preferences(
            user_id, False, False, False, False, False
        )
        self.put_multi(
            [
                self.create_model(user_models.UserStatsModel, id=user_id),
                self.create_model(
                    email_models.SentEmailModel,
                    id='signup.1',
                    recipient_id=user_id,
                    recipient_email='x@x.com',
                    sender_id=feconf.SYSTEM_COMMITTER_ID,
                    sender_email='noreply@x.com',
                    intent=feconf.EMAIL_INTENT_SIGNUP,
                    subject='Welcome!',
                    html_body='Welcome!',
                    sent_datetime=OLDER,
                ),
                self.create_model(
                    auth_models.UserIdentifiersModel,
                    id='gae_id',
                    user_id=user_id,
                ),
            ]
        )
        self.put_user('uid_b', 'x@x.com', last_logged_in=OLDER)

        self.run_job_and_ignore_output()

        self.assert_email(user_id, f'{user_id}@duplicate.invalid')
        self.assert_email('uid_b', 'x@x.com')

    def test_nothing_but_the_email_is_replaced(self) -> None:
        self.put_user('uid_a', 'x@x.com', last_logged_in=OLDER)
        self.put_user('uid_b', 'x@x.com', last_logged_in=NEWER)
        old_dict = user_models.UserSettingsModel.get_by_id('uid_a').to_dict()

        self.run_job_and_ignore_output()

        new_dict = user_models.UserSettingsModel.get_by_id('uid_a').to_dict()
        changed = {k for k in old_dict if old_dict[k] != new_dict[k]}
        self.assertEqual(changed, {'email', 'last_updated'})

    def test_emails_that_differ_only_by_case_are_duplicates(self) -> None:
        self.put_user('uid_a', 'X@x.com', last_logged_in=NEWER)
        self.put_user('uid_b', 'x@x.com', last_logged_in=OLDER)

        self.run_job_and_ignore_output()

        self.assert_email('uid_a', 'X@x.com')
        self.assert_email('uid_b', 'uid_b@duplicate.invalid')

    def test_user_who_logged_in_beats_user_who_never_did(self) -> None:
        self.put_user('uid_a', 'x@x.com', last_logged_in=OLDER)
        self.put_user('uid_b', 'x@x.com')

        self.run_job_and_ignore_output()

        self.assert_email('uid_a', 'x@x.com')
        self.assert_email('uid_b', 'uid_b@duplicate.invalid')

    def test_live_user_beats_deleted_user_with_activity(self) -> None:
        self.put_user('uid_a', 'x@x.com')
        self.put_user('uid_b', 'x@x.com', last_logged_in=NEWER, deleted=True)
        self.put_activity('uid_b')

        self.run_job_and_ignore_output()

        self.assert_email('uid_a', 'x@x.com')
        self.assert_email('uid_b', 'uid_b@duplicate.invalid')

    def test_emails_of_all_other_users_are_replaced(self) -> None:
        self.put_user('uid_a', 'x@x.com')
        self.put_user('uid_b', 'x@x.com')
        self.put_user('uid_c', 'x@x.com', last_logged_in=NEWER)

        self.run_job_and_ignore_output()

        self.assert_email('uid_a', 'uid_a@duplicate.invalid')
        self.assert_email('uid_b', 'uid_b@duplicate.invalid')
        self.assert_email('uid_c', 'x@x.com')

    def test_users_with_tied_ranks_are_reported(self) -> None:
        self.put_user('uid_a', 'x@x.com')
        self.put_user('uid_b', 'x@x.com')

        self.assert_job_output_is(
            [
                stderr(
                    'ERR: Users(user_ids=[\'uid_a\', \'uid_b\']) share an '
                    'email, but are tied for keeping it'
                ),
            ]
        )
        self.assert_email('uid_a', 'x@x.com')
        self.assert_email('uid_b', 'x@x.com')

    def test_profiles_are_ignored(self) -> None:
        # NOTE: Profiles share their parent's email by design.
        self.put_user('uid_a', 'x@x.com')
        self.put_user('uid_p', 'x@x.com', last_logged_in=NEWER)
        self.put_multi(
            [
                self.create_model(
                    auth_models.UserAuthDetailsModel,
                    id='uid_p',
                    parent_user_id='uid_a',
                )
            ]
        )

        self.assert_job_output_is([stdout('OK: 1')])
        self.assert_email('uid_a', 'x@x.com')
        self.assert_email('uid_p', 'x@x.com')

    def test_users_without_an_email_are_ignored(self) -> None:
        # NOTE: These users have no email to share.
        self.put_user('uid_a', '', last_logged_in=NEWER)
        self.put_user('uid_b', '')

        self.assert_job_output_is_empty()
        self.assert_email('uid_a', '')
        self.assert_email('uid_b', '')

    def test_users_without_a_settings_model_are_ignored(self) -> None:
        self.put_multi(
            [
                self.create_model(
                    auth_models.UserAuthDetailsModel,
                    id='uid_a',
                    firebase_auth_id='auth_id',
                )
            ]
        )

        self.assert_job_output_is_empty()

    def test_rerun_has_nothing_left_to_replace(self) -> None:
        self.put_user('uid_a', 'x@x.com', last_logged_in=NEWER)
        self.put_user('uid_b', 'uid_b@duplicate.invalid')

        self.assert_job_output_is([stdout('OK: 2')])

    def test_email_is_kept_by_user_with_highest_rank(self) -> None:
        self.put_user('uid_a', 'x@x.com', last_logged_in=NEWER)
        self.put_user('uid_b', 'x@x.com', last_logged_in=OLDER)

        with self.swap(
            user_email_dedupe_jobs,
            'get_email_conflict_rank',
            lambda user: user.user_id,
        ):
            self.run_job_and_ignore_output()

        self.assert_email('uid_a', 'uid_a@duplicate.invalid')
        self.assert_email('uid_b', 'x@x.com')

    def test_no_rank_can_take_the_email_of_an_active_user(self) -> None:
        self.put_user('uid_a', 'x@x.com')
        self.put_user('uid_b', 'x@x.com')
        self.put_activity('uid_a')

        with self.swap(
            user_email_dedupe_jobs,
            'get_email_conflict_rank',
            lambda user: user.user_id,
        ):
            self.run_job_and_ignore_output()

        self.assert_email('uid_a', 'x@x.com')
        self.assert_email('uid_b', 'x@x.com')

    def run_job_and_ignore_output(self) -> None:
        """Runs the job for its side effects on the datastore."""
        self.run_job()
        self._exit_pipeline_context()


class AuditEmailsLinkedToManyUsersJobTests(EmailConflictJobTestBase):
    JOB_CLASS = user_email_dedupe_jobs.AuditEmailsLinkedToManyUsersJob

    def test_replacements_are_reported_without_being_saved(self) -> None:
        self.put_user('uid_a', 'x@x.com', last_logged_in=OLDER)
        self.put_user('uid_b', 'x@x.com', last_logged_in=NEWER)

        self.assert_job_output_is(
            [
                stdout('OK: 1'),
                stdout(
                    'WOULD REPLACE EMAIL of User(user_id=\'uid_a\') because '
                    'User(keeper_id=\'uid_b\') keeps it'
                ),
            ]
        )
        self.assert_email('uid_a', 'x@x.com')
        self.assert_email('uid_b', 'x@x.com')
