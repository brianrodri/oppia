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

"""Unit tests for jobs.transforms.user_reference_transforms."""

from __future__ import annotations

from core.jobs import job_test_utils
from core.jobs.transforms import user_reference_transforms
from core.platform import models

import apache_beam as beam
from typing import Sequence

MYPY = False
if MYPY:  # pragma: no cover
    from mypy_imports import base_models, datastore_services, user_models

base_models, user_models = models.Registry.import_models(
    [models.Names.BASE_MODEL, models.Names.USER]
)

datastore_services = models.Registry.import_datastore_services()


class KeepUsersReferencedBySomeModelTests(job_test_utils.PipelinedTestBase):
    def put_multi(self, model_list: Sequence[base_models.BaseModel]) -> None:
        """Puts the given models into the datastore."""
        datastore_services.update_timestamps_multi(model_list)
        datastore_services.put_multi(model_list)

    def setUp(self) -> None:
        super().setUp()
        self.put_multi(
            [
                self.create_model(
                    user_models.CompletedActivitiesModel,
                    id='uid_learner',
                    exploration_ids=['exp_1'],
                ),
                self.create_model(
                    user_models.UserSettingsModel,
                    id='uid_settings_only',
                    email='a@x.com',
                ),
            ]
        )

    def test_no_user_ids_yields_nothing(self) -> None:
        self.assert_pcoll_empty(
            self.pipeline
            | beam.Create([])
            | user_reference_transforms.KeepUsersReferencedBySomeModel()
        )

    def test_yields_only_user_ids_that_a_model_refers_to(self) -> None:
        self.assert_pcoll_equal(
            self.pipeline
            | beam.Create(['uid_learner', 'uid_settings_only', 'uid_unknown'])
            | user_reference_transforms.KeepUsersReferencedBySomeModel(),
            ['uid_learner', 'uid_settings_only'],
        )

    def test_yields_each_user_id_once(self) -> None:
        self.put_multi(
            [
                self.create_model(
                    user_models.LearnerGoalsModel,
                    id='uid_learner',
                    topic_ids_to_learn=['topic_1'],
                )
            ]
        )

        self.assert_pcoll_equal(
            self.pipeline
            | beam.Create(['uid_learner'])
            | user_reference_transforms.KeepUsersReferencedBySomeModel(),
            ['uid_learner'],
        )

    def test_references_from_excluded_models_do_not_count(self) -> None:
        self.assert_pcoll_equal(
            self.pipeline
            | beam.Create(['uid_learner', 'uid_settings_only'])
            | user_reference_transforms.KeepUsersReferencedBySomeModel(
                excluded_model_classes=[user_models.UserSettingsModel]
            ),
            ['uid_learner'],
        )
