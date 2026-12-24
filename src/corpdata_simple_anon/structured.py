from __future__ import annotations

import re

from .entities import EMAIL_RE, PLACEHOLDERS, TOKEN_RE, Mention
from .redactions import SECRET_FIELDS, mask_field

SOURCES = {
    "jira",
    "confluence",
    "youtrack",
    "mattermost",
    "trello",
    "figma",
    "slack",
    "telegram",
    "discord",
    "generic",
}
NAME_KEYS = {"name", "displayname", "fullname", "publicname", "firstname", "lastname", "realname", "nickname"}
EMAIL_KEYS = {"email", "emailaddress"}
PHONE_KEYS = {"phone", "phonenumber", "mobile", "mobilephone", "workphone", "telephone"}
HANDLE_KEYS = {"username", "login", "handle"}
USER_TYPES = {"User", "VcsUnresolvedUser"}
USER_CONTEXT = {
    "user",
    "users",
    "author",
    "assignee",
    "reporter",
    "creator",
    "updatedby",
    "membercreator",
    "member",
    "members",
    "owner",
    "actor",
    "reviewer",
    "ownusers",
    "individuals",
}
USER_REFS = {
    "userid",
    "authorid",
    "assigneeid",
    "accountid",
    "ownerid",
    "creatorid",
    "reporterid",
    "fromid",
    "toid",
    "assignedtoid",
    "lastownerid",
    "memberid",
    "memberuserids",
    "actorid",
    "reviewerid",
    "mentioneduserids",
    "idmembercreator",
    "idmember",
    "idmembers",
    "idmembervoted",
    "idmembersvoted",
    "idmemberinviter",
}
PERSONAL_FIELDS = {
    "inn": "INN",
    "taxid": "INN",
    "ogrn": "OGRN",
    "ogrnip": "OGRN",
    "snils": "SNILS",
    "passport": "PASSPORT",
    "passportnumber": "PASSPORT",
    "bankaccount": "ACCOUNT",
}
DOCUMENT_FIELDS = {"contractnumber", "documentnumber", "agreementnumber"}
TECHNICAL_KEYS = {
    "id",
    "key",
    "issueid",
    "issuekey",
    "issuenumber",
    "taskid",
    "taskkey",
    "tasknumber",
    "projectid",
    "projectkey",
    "shortname",
    "articleid",
    "channelid",
    "threadid",
    "rootid",
    "postid",
    "commentid",
    "fileid",
    "attachmentid",
    "parentid",
    "idreadable",
    "createdat",
    "updatedat",
    "createat",
    "updateat",
    "timestamp",
    "date",
    "size",
    "count",
    "version",
    "source",
}


def keyname(value: str) -> str:
    return re.sub(r"[^a-z0-9]", "", value.lower())


def source_for(path: str, explicit: str = "generic") -> str:
    for part in path.lower().split("/"):
        candidate = part.split(".")[0]
        if candidate in SOURCES - {"generic"}:
            return candidate
    return explicit


def profile_values(row: dict, context: str):
    fields = {keyname(k): v for k, v in row.items()}
    declared_type = row.get("$type")
    typed_user = isinstance(declared_type, str) and declared_type in USER_TYPES
    if isinstance(declared_type, str) and not typed_user:
        return None
    is_user = (
        typed_user
        or context in USER_CONTEXT
        or "accountid" in fields
        or (fields.get("object") == "profile" and fields.get("scope") == "user")
        or (
            any(k in fields for k in HANDLE_KEYS | EMAIL_KEYS)
            and any(k in fields for k in ("id", "ringid", "userid"))
            and not fields.keys() & {"idboard", "idlist", "channelid", "issueid", "issuekey", "idreadable", "spaceid"}
        )
    )
    if not is_user:
        return None
    identifiers = [
        str(fields[k])
        for k in ("accountid", "id", "userid", "ringid", "key")
        if type(fields.get(k)) in (str, int) and str(fields[k])
    ]
    if not identifiers:
        return None
    if TOKEN_RE.fullmatch(identifiers[0]):
        return None
    name = next(
        (
            fields[k]
            for k in ("displayname", "fullname", "realname", "publicname", "name")
            if isinstance(fields.get(k), str) and fields[k].strip()
        ),
        "",
    )
    name = name or " ".join(str(fields.get(k) or "") for k in ("firstname", "lastname")).strip()
    email = next((fields[k] for k in EMAIL_KEYS if isinstance(fields.get(k), str) and fields[k]), "")
    handle = next((fields[k] for k in HANDLE_KEYS if isinstance(fields.get(k), str) and fields[k]), "")
    return identifiers, name, email, handle


BUSINESS_FIELDS = {
    'company': 'COMPANY', 'companyname': 'COMPANY', 'organization': 'COMPANY',
    'organizationname': 'COMPANY', 'productname': 'PRODUCT', 'projectname': 'PROJECT',
}


def secret_field(key):
    return keyname(key) in SECRET_FIELDS or key.casefold() in {'пароль', 'токен'}


def business_kind(row, context, field):
    if field in BUSINESS_FIELDS:
        return BUSINESS_FIELDS[field]
    if field != 'name':
        return None
    if context in {'project', 'projects'} or row.get('$type') == 'Project' or 'shortName' in row:
        return 'PROJECT'
    if context in {'company', 'companies', 'organization', 'organizations'} or row.get('$type') == 'Organization':
        return 'COMPANY'
    if context in {'product', 'products'}:
        return 'PRODUCT'
    return None


def scan_users(value, state, source: str, namespace: str, context: str = ""):
    if isinstance(value, list):
        for item in value:
            scan_users(item, state, source, namespace, context)
    elif isinstance(value, dict):
        declared = value.get("source")
        if isinstance(declared, str) and declared in SOURCES:
            source = declared
        profile = profile_values(value, context)
        if profile:
            identifiers, name, email, handle = profile
            first = None
            for identifier in identifiers:
                current = state.observe_user(
                    source, namespace + ":" + source, identifier, name, email, handle,
                    profile_id=identifiers[0],
                )
                first = state.merge(first, current) if first else current
        for key, child in value.items():
            field = keyname(key)
            if secret_field(key):
                state.secrets.remember(child)
                continue
            if isinstance(child, str) and child.strip() and not TOKEN_RE.fullmatch(child):
                if field in {'shortname', 'projectkey'} or (
                    field == 'key' and business_kind(value, context, 'name') == 'PROJECT'
                ):
                    state.project_keys.add(child)
                if field in {'idreadable', 'issuekey', 'taskkey', 'key'} and '-' in child:
                    prefix, _, number = child.rpartition('-')
                    if number.isdigit() and prefix:
                        state.project_keys.add(prefix)
                kind = business_kind(value, context, field)
                if kind and not profile:
                    state.learn(Mention(kind, child, child))
                if field in PERSONAL_FIELDS.keys() | DOCUMENT_FIELDS:
                    state.learn(Mention(PERSONAL_FIELDS.get(field, 'NUMBER'), child, child))
                if field in PHONE_KEYS | EMAIL_KEYS:
                    state.learn(Mention('PHONE' if field in PHONE_KEYS else 'EMAIL', child, child))
            child_context = 'user' if value.get('type') == 'mention' and key == 'attrs' else field
            if isinstance(child, (dict, list)):
                scan_users(child, state, source, namespace, child_context)


def transform_record(value, engine, source: str, namespace: str, context: str = "", discover=False):
    text = engine.discover if discover else engine.clean
    if isinstance(value, list):
        return [transform_record(v, engine, source, namespace, context, discover) for v in value]
    if not isinstance(value, dict):
        return text(value) if isinstance(value, str) else value
    declared = value.get("source")
    if isinstance(declared, str) and declared in SOURCES:
        source = declared
    scope = namespace + ":" + source
    profile = profile_values(value, context)
    person = engine.state.account(scope, profile[0][0]) if profile else None
    result = {}
    for key, child in value.items():
        field = keyname(key)
        out_key = text(key) if "@" in key or any(c.isspace() for c in key) else key
        if out_key in result:
            from .entities import AnonError

            raise AnonError("Replacement caused duplicate JSON keys; file excluded to preserve structure")
        if secret_field(key):
            result[out_key] = mask_field(child)
            continue
        if not person and isinstance(child, str) and child.strip() and not TOKEN_RE.fullmatch(child):
            kind = business_kind(value, context, field)
            if kind:
                result[out_key] = engine.state.learn(Mention(kind, child, child))
                continue
        metadata = (
            key == "$type"
            or field == "emptyfieldtext"
            or (field == "reaction" and (value.get("$type") == "Reaction" or context in {"reaction", "reactions"}))
        )
        if metadata and not isinstance(child, (dict, list)):
            result[out_key] = child
            continue
        if discover:
            if field in USER_REFS and isinstance(child, list):
                result[out_key] = [
                    transform_record(v, engine, source, namespace, field, True) if isinstance(v, dict) else v
                    for v in child
                ]
            elif type(child) in (str, int) and (
                field in EMAIL_KEYS | PHONE_KEYS | USER_REFS
                or person and field in NAME_KEYS | HANDLE_KEYS | {'id', 'ringid', 'key', 'avatarurl'}
            ):
                result[out_key] = child
            elif field in PERSONAL_FIELDS.keys() | DOCUMENT_FIELDS and type(child) in (str, int):
                if type(child) is int:
                    engine.state.learn(Mention(PERSONAL_FIELDS.get(field, "NUMBER"), str(child), str(child)))
                result[out_key] = child
            elif field not in TECHNICAL_KEYS or field in EMAIL_KEYS | PHONE_KEYS:
                child_context = "user" if value.get("type") == "mention" and key == "attrs" else field
                result[out_key] = transform_record(child, engine, source, namespace, child_context, True)
            else:
                result[out_key] = child
        elif person and field in {"id", "accountid", "userid", "ringid", "key"}:
            result[out_key] = person["public_id"] if child is not None else None
        elif person and field in NAME_KEYS:
            result[out_key] = person["token"] if child else child
        elif person and field == "avatarurl" and isinstance(child, str):
            result[out_key] = ""
        elif person and field in HANDLE_KEYS and isinstance(child, str):
            result[out_key] = (
                child if not child.strip() or TOKEN_RE.fullmatch(child)
                else PLACEHOLDERS["EMAIL"] if EMAIL_RE.fullmatch(child)
                else engine.state.observe_handle(child, person["id"])
            )
        elif field in EMAIL_KEYS | PHONE_KEYS and isinstance(child, (str, int)):
            result[out_key] = PLACEHOLDERS["EMAIL" if field in EMAIL_KEYS else "PHONE"] if child else child
        elif field in PERSONAL_FIELDS and type(child) in (str, int):
            result[out_key] = PLACEHOLDERS[PERSONAL_FIELDS[field]] if child else child
        elif field in DOCUMENT_FIELDS and type(child) in (str, int):

            result[out_key] = (
                child if not child or TOKEN_RE.fullmatch(str(child))
                else engine.state.learn(Mention("NUMBER", str(child), str(child)))
            )
        elif field in USER_REFS and isinstance(child, list):
            result[out_key] = [
                transform_record({key: entry}, engine, source, namespace)[key]
                if type(entry) in (str, int)
                else transform_record(entry, engine, source, namespace, field)
                for entry in child
            ]
        elif field in USER_REFS and type(child) in (str, int):
            identifier = str(child)
            if TOKEN_RE.fullmatch(identifier):
                result[out_key] = child
                continue
            if source == "telegram" and identifier.startswith("user"):
                identifier = identifier[4:]
            reference = engine.state.account(scope, identifier)
            if reference is None and identifier:
                entity_id = engine.state.observe_user(source, scope, identifier)
                reference = engine.state.entity(entity_id)
            result[out_key] = reference["public_id"] if reference else child
        elif field in TECHNICAL_KEYS and not isinstance(child, (dict, list)):
            result[out_key] = child
        else:
            child_context = "user" if value.get("type") == "mention" and key == "attrs" else field
            result[out_key] = transform_record(child, engine, source, namespace, child_context, False)
    return result
