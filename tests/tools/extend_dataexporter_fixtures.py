import json
from copy import deepcopy
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1] / "fixtures"
EXPORTS = ROOT / "dataexporter"
SERVICES = ("jira", "youtrack", "mattermost", "confluence", "trello", "figma")
TIMESTAMP = "2026-12-24T10:00:00Z"
TEXT = "Анна Соколова; anna@example.test; +7 (999) 123-45-67; ИНН 7707083893; ОГРН 1027700132195."


def profile(service, reviewer=False):
    identifier = f"compat-{service}-" + ("reviewer" if reviewer else "user")
    name = "Анна Соколова" if reviewer else "Иван Петров"
    email = "anna@example.test" if reviewer else "ivan@example.test"
    handle = "compat.reviewer" if reviewer else "compat.demo"
    if service == "jira":
        return {"accountId": identifier, "displayName": name, "emailAddress": email,
                "active": True, "accountType": "atlassian", "timeZone": "UTC"}
    if service == "youtrack":
        return {"$type": "User", "id": identifier, "ringId": identifier,
                "fullName": name, "login": handle, "email": email, "banned": False,
                "avatarUrl": "https://example.test/avatar/synthetic.png"}
    if service == "figma":
        return {"id": identifier, "handle": handle, "email": email,
                "img_url": "https://example.test/avatar/synthetic.png"}
    return {"id": identifier, "accountId": identifier, "displayName": name,
            "fullName": name, "username": handle, "email": email, "active": True}


def write_rows(path, rows):
    path.write_text("".join(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n"
                            for row in rows), encoding="utf-8")


def edit(service, filename, change):
    path = EXPORTS / service / filename
    rows = [json.loads(line) for line in path.read_text().splitlines() if line.strip()]
    write_rows(path, change(rows))


def enrich_issue(rows, service):
    user, reviewer = profile(service), profile(service, True)
    row = rows[0]
    if service == "jira":
        row["fields"]["comment"] = {
            "startAt": 0, "maxResults": 100, "total": 1,
            "comments": [{"id": "comment-2", "author": reviewer, "updateAuthor": user,
                          "body": {"type": "doc", "version": 1, "content": [{"type": "paragraph",
                                   "content": [{"type": "text", "text": TEXT}]}]},
                          "created": TIMESTAMP, "updated": TIMESTAMP, "jsdPublic": False}],
        }
        row["fields"]["worklog"] = {
            "startAt": 0, "maxResults": 100, "total": 1,
            "worklogs": [{"id": "worklog-1", "issueId": "42", "author": reviewer, "updateAuthor": user,
                          "comment": TEXT, "created": TIMESTAMP, "updated": TIMESTAMP,
                          "started": TIMESTAMP, "timeSpent": "1h", "timeSpentSeconds": 3600}],
        }
        row["fields"]["watches"]["watchers"] = [user, reviewer]
        row["fields"]["watches"]["watchCount"] = 2
        row["fields"]["votes"]["voters"] = [reviewer]
    elif service == "youtrack":
        row["customFields"][0]["value"] = [user, reviewer]
        row["watchers"]["issueWatchers"] = [user, reviewer]
        row["voters"]["voters"] = [user, reviewer]
        row["votes"] = 2
    return rows


def enrich_posts(rows):
    user, reviewer = "compat-mattermost-user", "compat-mattermost-reviewer"
    row = rows[0]
    row["metadata"]["reactions"] = [
        {"user_id": identifier, "post_id": row["id"], "emoji_name": "eyes", "create_at": 123}
        for identifier in (user, reviewer)
    ]
    row["metadata"]["acknowledgements"] = [
        {"user_id": identifier, "post_id": row["id"], "acknowledged_at": 123}
        for identifier in (user, reviewer)
    ]
    row["participants"] = [{"user_id": user}, {"user_id": reviewer}]
    row["props"]["attachments"][0].update(author_name="Анна Соколова", title=TEXT,
                                        title_link="https://example.test/docs", footer=TEXT,
                                        image_url="https://example.test/image.png", color="#336699")
    return rows


def enrich_pages(rows):
    row = rows[0]
    reviewer = profile("confluence", True)
    row["history"]["contributors"] = {"publishers": {"users": [reviewer], "userKeys": []}}
    users = row["restrictions"]["read"]["restrictions"]["user"]["results"]
    users[:] = [users[0], reviewer]
    row["body"]["atlas_doc_format"] = {"value": json.dumps({"type": "doc", "content": [TEXT]},
                                                          ensure_ascii=False),
                                       "representation": "atlas_doc_format"}
    row["labels"] = {"results": [{"id": "label-1", "name": "import", "prefix": "global"}],
                     "meta": {"hasMore": False, "cursor": None}, "_links": {}}
    row["properties"] = {"results": [{"id": "property-1", "key": "contact", "value": {"text": TEXT},
                                      "version": {"number": 1, "createdAt": TIMESTAMP,
                                                  "authorId": reviewer["id"], "message": TEXT}}],
                         "meta": {"hasMore": False, "cursor": None}, "_links": {}}
    row["likes"] = {"results": [{"accountId": reviewer["id"]}],
                    "meta": {"hasMore": False, "cursor": None}, "_links": {}}
    return rows


def enrich_cards(rows):
    row = rows[0]
    identifier = "compat-trello-reviewer"
    row["idMembers"] = ["compat-trello-user", identifier]
    row["idMembersVoted"] = ["compat-trello-user", identifier]
    row["membersVoted"] = [profile("trello"), profile("trello", True)]
    row["badges"]["votes"] = 2
    row["badges"]["comments"] = 2
    return rows


def paths(value, prefix=""):
    result = set()
    if isinstance(value, dict):
        for key, child in value.items():
            path = f"{prefix}.{key}" if prefix else key
            result.add(path)
            result.update(paths(child, path))
    elif isinstance(value, list):
        for child in value:
            result.update(paths(child, prefix + "[]"))
    return result


def contract(service):
    observed, counts = set(), {}
    root = EXPORTS / service
    for path in sorted(root.rglob("*")):
        if path.suffix not in {".json", ".jsonl"}:
            continue
        data = path.read_text()
        rows = [json.loads(line) for line in data.splitlines() if line.strip()] if path.suffix == ".jsonl" else [json.loads(data)]
        counts[path.relative_to(root).as_posix()] = len(rows)
        if path.name != "report.json":
            for row in rows:
                observed.update(paths(row))
    basis = "Synthetic DataExporter writer output with native API fields"
    if service == "confluence":
        basis += "; checked against DataExporter confluence/tests/official-v1.json and official-v2.json"
    return {"basis": basis, "observed_real_api_export": False,
            "file_count": sum(path.is_file() for path in root.rglob("*")),
            "records_per_file": counts, "field_paths": sorted(observed)}


def refresh_report(service):
    root = EXPORTS / service
    path = root / "report.json"
    report = json.loads(path.read_text())
    report["catalogs"]["users"] = 2
    for name, resource in report.get("resources", {}).items():
        file = root / name
        if file.is_file() and file.suffix == ".jsonl":
            resource["count"] = sum(bool(line.strip()) for line in file.read_text().splitlines())
    if "records" in report["counts"]:
        report["counts"]["records"] = sum(
            sum(bool(line.strip()) for line in file.read_text().splitlines())
            for file in root.rglob("*.jsonl") if file.name not in {"users.jsonl", "files.jsonl"}
        )
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")


def main():
    for service in SERVICES:
        reviewer = profile(service, True)
        identifier = reviewer.get("accountId", reviewer.get("id"))
        roster = {"source": service, "id": identifier, "display_name": "Анна Соколова",
                  "username": "compat.reviewer", "email": "anna@example.test"}
        edit(service, "users.jsonl", lambda rows, roster=roster: [rows[0], roster])
    for filename in ("issues.jsonl", "projects/TEAM/issues.jsonl"):
        edit("jira", filename, lambda rows: enrich_issue(rows, "jira"))
    edit("youtrack", "issues.jsonl", lambda rows: enrich_issue(rows, "youtrack"))
    for filename in ("posts.jsonl", "channels/abc/posts.jsonl"):
        edit("mattermost", filename, enrich_posts)
    edit("mattermost", "channels/abc/members.jsonl", lambda rows: [
        {"channel_id": "abc", "user_id": "compat-mattermost-reviewer", "roles": "channel_user",
         "last_viewed_at": 123, "msg_count": 12, "mention_count": 0,
         "notify_props": {"desktop": "default", "push": "default", "mark_unread": "all"},
         "last_update_at": 123, "scheme_user": True, "scheme_admin": False, "scheme_guest": False},
    ])
    edit("mattermost", "channels/abc/reactions.jsonl", lambda rows: [
        {"post_id": "p1", "user_id": "compat-mattermost-reviewer", "emoji_name": "eyes", "create_at": 123},
    ])
    edit("confluence", "pages.jsonl", enrich_pages)
    edit("confluence", "pages/1/likes/users.jsonl", lambda rows: [{"accountId": "compat-confluence-reviewer"}])
    edit("confluence", "groups/g/members.jsonl", lambda rows: [profile("confluence", True)])
    edit("trello", "boards/archived/cards.jsonl", enrich_cards)
    edit("trello", "boards/archived/checklists.jsonl", lambda rows: [
        {"id": "ck", "idBoard": "archived", "idCard": "c", "name": "Review", "pos": 65535,
         "checkItems": [{"id": "item", "name": TEXT, "state": "complete", "pos": 1,
                         "idChecklist": "ck", "idMember": "compat-trello-reviewer", "due": TIMESTAMP,
                         "dueReminder": 30, "nameData": {"emoji": {}}}]},
    ])
    edit("trello", "boards/archived/history.jsonl", lambda rows: [rows[0], {
        "id": "action-2", "idMemberCreator": "compat-trello-reviewer", "type": "commentCard",
        "date": TIMESTAMP, "memberCreator": profile("trello", True),
        "data": {"text": TEXT, "card": {"id": "c", "name": "Synthetic card", "idShort": 42},
                 "board": {"id": "archived", "name": "Synthetic board", "shortLink": "board123"}},
    }])
    edit("trello", "boards/archived/memberships.jsonl", lambda rows: [{
        "id": "membership-1", "idMember": "compat-trello-reviewer", "memberType": "normal",
        "unconfirmed": False, "deactivated": False,
    }])
    edit("figma", "files/K/comments.jsonl", lambda rows: [rows[0], {
        "id": "comment-2", "file_key": "K", "parent_id": "c1", "message": TEXT,
        "created_at": TIMESTAMP, "resolved_at": None, "order_id": "2",
        "user": profile("figma", True),
        "client_meta": {"node_id": "1:3", "node_offset": {"x": 1.5, "y": 2.5}},
    }])
    edit("figma", "files/K/reactions.jsonl", lambda rows: [rows[0], {
        "user": profile("figma", True), "emoji": ":eyes:", "comment_id": "comment-2", "created_at": TIMESTAMP,
    }])
    edit("figma", "files/K/history.jsonl", lambda rows: [rows[0], {
        "version": {"id": "2", "label": "Review", "description": TEXT,
                    "created_at": TIMESTAMP, "user": profile("figma", True), "thumbnail_url": None},
        "file": {**deepcopy(rows[0]["file"]), "version": "2"},
    }])
    for service in SERVICES:
        refresh_report(service)
    result = {"exporter_commit": "cf9d211ddc8e04655efe6208afff2d7f4eb4b15e",
              "scope": "Unique JSON/JSONL field paths across payloads and catalogs, excluding report.json",
              "services": {service: contract(service) for service in SERVICES}}
    (ROOT / "dataexporter_schema.json").write_text(json.dumps(result, indent=2) + "\n")
    print(json.dumps({service: {"paths": len(data["field_paths"]), "files": data["file_count"]}
                      for service, data in result["services"].items()}, indent=2))


if __name__ == "__main__":
    main()
