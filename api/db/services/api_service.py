#
#  Copyright 2024 The InfiniFlow Authors. All Rights Reserved.
#
#  Licensed under the Apache License, Version 2.0 (the "License");
#  you may not use this file except in compliance with the License.
#  You may obtain a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
#  Unless required by applicable law or agreed to in writing, software
#  distributed under the License is distributed on an "AS IS" BASIS,
#  WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
#  See the License for the specific language governing permissions and
#  limitations under the License.
#
from contextlib import nullcontext
from datetime import datetime

import peewee

from api.db import APIKeyLastResult, APIKeyType
from api.db.db_models import DB, API4Conversation, APIToken, Dialog, ScopedAPIToken
from api.db.services.common_service import CommonService
from common.time_utils import current_timestamp, datetime_format


class APITokenService(CommonService):
    model = APIToken

    @staticmethod
    def change_type(record, changes):
        """Move a key between tables without rotating its credential or resetting usage."""
        source = type(record)
        target = ScopedAPIToken if source is APIToken else APIToken
        db = source._meta.database
        identity = (source.tenant_id == record.tenant_id) & (source.token == record.token)
        with db.connection_context() if db.is_closed() else nullcontext(), db.atomic():
            query = source.select().where(identity)
            if db.for_update:
                query = query.for_update()
            current = query.get_or_none()
            if current is None or target.select().where(target.token == record.token).exists():
                return None
            # Reject concurrent administrator edits, but include calls made since validation.
            for field in ("name", "enabled", "allowed_dataset_ids", "expires_at"):
                if getattr(current, field, None) != getattr(record, field, None):
                    return None
            values = {key: value for key, value in current.to_dict().items() if key in target._meta.fields}
            values.update(changes)
            # Single-row DataBaseModel.insert resets create_time, even when supplied.
            target.insert_many([values]).execute()
            if source.delete().where(identity).execute() != 1:
                raise RuntimeError("API key changed during conversion")
            return values

    @classmethod
    @DB.connection_context()
    def used(cls, token):
        return cls.model.update({
            "update_time": current_timestamp(),
            "update_date": datetime_format(datetime.now()),
        }).where(
            cls.model.token == token
        )

    @classmethod
    @DB.connection_context()
    def delete_by_tenant_id(cls, tenant_id):
        return cls.model.delete().where(cls.model.tenant_id == tenant_id).execute()


class ScopedAPITokenService(CommonService):
    model = ScopedAPIToken


class APIKeyUsageService:
    _models = {
        APIKeyType.FULL_ACCESS: APIToken,
        APIKeyType.RETRIEVAL: ScopedAPIToken,
    }

    @classmethod
    def record(
        cls,
        token: str,
        key_type: APIKeyType,
        result: APIKeyLastResult,
        retrieval_started: bool,
        used_at: datetime,
    ) -> None:
        model = cls._models[key_type]

        def increment(table):
            return table.update(
                total_calls=table.total_calls + 1,
                retrieval_calls=table.retrieval_calls + (1 if retrieval_started else 0),
                last_used_at=used_at,
                last_result=result.value,
            ).where(table.token == token).execute()

        # Return a connection opened by the response hook. Peewee's connection
        # context would also close a connection owned by an enclosing caller.
        db = model._meta.database
        with db.connection_context() if db.is_closed() else nullcontext():
            if not increment(model):
                # A request may finish after the key was moved to its new table.
                increment(ScopedAPIToken if model is APIToken else APIToken)


class API4ConversationService(CommonService):
    model = API4Conversation

    @staticmethod
    def _normalize_query_date(value, is_end=False):
        if "T" in value:
            value = datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone().replace(tzinfo=None).strftime("%Y-%m-%d %H:%M:%S")
        elif len(value) == 10:
            value = f"{value} 23:59:59" if is_end else f"{value} 00:00:00"
        return value

    @classmethod
    @DB.connection_context()
    def get_list(cls, dialog_id, tenant_id,
                 page_number, items_per_page,
                 orderby, desc, id=None, user_id=None, include_dsl=True, keywords="",
                 from_date=None, to_date=None, exp_user_id=None
                 ):
        if include_dsl:
            sessions = cls.model.select().where(cls.model.dialog_id == dialog_id)
        else:
            fields = [field for field in cls.model._meta.fields.values() if field.name != 'dsl']
            sessions = cls.model.select(*fields).where(cls.model.dialog_id == dialog_id)
        if id:
            sessions = sessions.where(cls.model.id == id)
        if user_id:
            sessions = sessions.where(cls.model.user_id == user_id)
        if keywords:
            sessions = sessions.where(peewee.fn.LOWER(cls.model.message).contains(keywords.lower()))
        date_field = cls.model.update_date if orderby.startswith("update_") else cls.model.create_date
        if from_date:
            sessions = sessions.where(date_field >= cls._normalize_query_date(from_date))
        if to_date:
            sessions = sessions.where(date_field <= cls._normalize_query_date(to_date, is_end=True))
        if exp_user_id:
            sessions = sessions.where(cls.model.exp_user_id == exp_user_id)
        if desc:
            sessions = sessions.order_by(cls.model.getter_by(orderby).desc())
        else:
            sessions = sessions.order_by(cls.model.getter_by(orderby).asc())
        count = sessions.count()
        sessions = sessions.paginate(page_number, items_per_page)

        return count, list(sessions.dicts())
    
    @classmethod
    @DB.connection_context()
    def get_names(cls, dialog_id, exp_user_id):
        fields = [cls.model.id, cls.model.name,]
        sessions = cls.model.select(*fields).where(
            cls.model.dialog_id == dialog_id,
            cls.model.exp_user_id == exp_user_id
            ).order_by(cls.model.getter_by("create_date").desc())

        return list(sessions.dicts())

    @classmethod
    @DB.connection_context()
    def append_message(cls, id, conversation):
        cls.update_by_id(id, conversation)
        return cls.model.update(round=cls.model.round + 1).where(cls.model.id == id).execute()

    @classmethod
    @DB.connection_context()
    def stats(cls, tenant_id, from_date, to_date, source=None):
        if len(to_date) == 10:
            to_date += " 23:59:59"
        return cls.model.select(
            cls.model.create_date.truncate("day").alias("dt"),
            peewee.fn.COUNT(
                cls.model.id).alias("pv"),
            peewee.fn.COUNT(
                cls.model.user_id.distinct()).alias("uv"),
            peewee.fn.SUM(
                cls.model.tokens).alias("tokens"),
            peewee.fn.SUM(
                cls.model.duration).alias("duration"),
            peewee.fn.AVG(
                cls.model.round).alias("round"),
            peewee.fn.SUM(
                cls.model.thumb_up).alias("thumb_up")
        ).join(Dialog, on=((cls.model.dialog_id == Dialog.id) & (Dialog.tenant_id == tenant_id))).where(
            cls.model.create_date >= from_date,
            cls.model.create_date <= to_date,
            cls.model.source == source
        ).group_by(cls.model.create_date.truncate("day")).dicts()

    @classmethod
    @DB.connection_context()
    def delete_by_dialog_ids(cls, dialog_ids):
        return cls.model.delete().where(cls.model.dialog_id.in_(dialog_ids)).execute()
