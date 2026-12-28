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

"""Beam transforms for working with users."""

from __future__ import annotations

from collections import abc

from core.platform import models

import apache_beam as beam

MYPY = False
if MYPY:  # pragma: no cover
    from mypy_imports import base_models, datastore_services

(base_models,) = models.Registry.import_models([models.Names.BASE_MODEL])

datastore_services = models.Registry.import_datastore_services()


# TODO(#15613): Here we use MyPy ignore because Apache Beam lacks type hints.
class KeepUsersReferencedBySomeModel(beam.PTransform):  # type: ignore[misc]
    """Keeps the user IDs that some storage model refers to.

    Each storage model class checks every user ID once, with its own
    has_reference_to_user_id(), so this costs one query per class and user.
    Only use it on a small collection of user IDs.
    """

    def __init__(
        self,
        excluded_model_classes: abc.Iterable[type[base_models.BaseModel]] = (),
        label: str | None = None,
    ) -> None:
        """Initializes the transform.

        Args:
            excluded_model_classes: iterable(type(BaseModel)). The classes whose
                references don't count.
            label: str|None. The label of the transform.
        """
        super().__init__(label=label)
        excluded = frozenset(excluded_model_classes)
        # NOTE: Models with the NOT_APPLICABLE deletion policy never refer to
        # users, so they are skipped to save queries.
        self.model_classes_to_query = [
            model_class
            for model_class in models.Registry.get_all_storage_model_classes()
            if model_class not in excluded
            and model_class.get_deletion_policy()
            != base_models.DELETION_POLICY.NOT_APPLICABLE
        ]

    def expand(self, user_ids: beam.PCollection[str]) -> beam.PCollection[str]:
        """Returns the user IDs that some model refers to, each once.

        Args:
            user_ids: PCollection[str]. The user IDs to check.

        Returns:
            PCollection[str]. The user IDs that some model refers to.
        """
        return (
            user_ids.pipeline
            | 'Create model classes to query'
            >> beam.Create(self.model_classes_to_query)
            | 'Get user IDs referenced by each model class'
            >> beam.FlatMap(
                _yield_user_ids_referenced_by_model_class,
                beam.pvalue.AsIter(user_ids),
            )
            # NOTE: Pylint mistakes beam.Distinct, a decorated PTransform, for a
            # function that is missing its input.
            | 'Drop repeated user IDs' >> beam.Distinct()  # pylint: disable=no-value-for-parameter
        )


def _yield_user_ids_referenced_by_model_class(
    model_class: type[base_models.BaseModel], user_ids: abc.Iterable[str]
) -> abc.Iterator[str]:
    """Yields the user IDs that the model class refers to.

    Args:
        model_class: type(BaseModel). The model class to query.
        user_ids: iterable(str). The user IDs to check.

    Yields:
        str. A user ID that the model class refers to.
    """
    with datastore_services.get_ndb_context():
        for user_id in user_ids:
            if model_class.has_reference_to_user_id(user_id):
                yield user_id
