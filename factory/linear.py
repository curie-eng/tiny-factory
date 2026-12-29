"""One Linear team. Trust immutable member IDs, never display names."""
import hashlib
import re
from datetime import datetime
from uuid import NAMESPACE_URL, uuid5

import httpx

from .domain import dedupe_comment, member_user, normalize_labels

MARKER = re.compile(r"<!--[^>]{1,200}-->")


class Linear:
    login = "factory[bot]"
    source = "linear"

    def __init__(self, key, team, users, client=None):
        if not team or not isinstance(users, dict) or not all(isinstance(u, str) and u for u in users.values()):
            raise ValueError("Configure a Linear team and a member ID to GitHub login mapping.")
        self.team, self.users = team, users
        self.client = client or httpx.Client(timeout=20, headers={"Authorization": key})
        self.viewer = None

    def query(self, doc, **variables):
        try:
            response = self.client.post("https://api.linear.app/graphql",
                                        json={"query": doc, "variables": variables})
            data = response.raise_for_status().json()
            if data.get("errors") or not data.get("data"):
                raise ValueError
            return data["data"]
        except (httpx.HTTPError, ValueError):
            raise RuntimeError("Linear request failed.") from None

    def pages(self, field, fields, **variables):
        cursor = None
        while True:
            selection = "{nodes {" + fields + "} pageInfo {hasNextPage endCursor}}"
            if field == "issues":
                query = "query($filter: IssueFilter!, $after: String){issues(first:50,after:$after,filter:$filter)" + selection + "}"
                page = self.query(query, after=cursor, **variables)[field]
            else:
                query = ("query($id: String!, $after: String){issue(id:$id){" + field
                         + "(first:50,after:$after)" + selection + "}}")
                page = self.query(query, after=cursor, **variables)["issue"][field]
            yield from page["nodes"]
            info = page["pageInfo"]
            if not info["hasNextPage"]:
                break
            if not info["endCursor"] or info["endCursor"] == cursor:
                raise RuntimeError("Invalid Linear pagination.")
            cursor = info["endCursor"]

    def _viewer(self):
        if not self.viewer:
            self.viewer = self.query("{viewer{id}}")["viewer"]["id"]
        return self.viewer

    def user(self, user):
        uid = (user or {}).get("id")
        return member_user(self.users, uid, (user or {}).get("displayName") or "Linear",
                           bool(uid and uid == self.viewer), self.login)

    def _factory_comment(self, row, issue_id):
        uid = (row.get("user") or {}).get("id")
        if not uid or uid != self.viewer:
            return False
        if self.viewer not in self.users:
            return True
        cid = (row.get("id") or "").lower()
        if not issue_id or not cid:
            return False
        return any(cid == str(uuid5(NAMESPACE_URL, issue_id + m)) for m in MARKER.findall(row.get("body") or ""))

    def verify(self):
        try:
            result = self.query("""query($key:String!){viewer{id} teams(filter:{key:{eq:$key}}){
                nodes{key members(first:250){nodes{id}}}}}""", key=self.team)
            team = result["teams"]["nodes"][0]
            if not result["viewer"]["id"] or team["key"] != self.team or not set(self.users) <= {
                    u["id"] for u in team["members"]["nodes"]}:
                raise ValueError("Check the team key and member IDs.")
        finally:
            self.client.close()

    def _label_nodes(self, fields="name"):
        cursor = None
        while True:
            page = self.query("query($after:String){issueLabels(first:100,after:$after){nodes{"
                              + fields + " team{key}} pageInfo{hasNextPage endCursor}}}", after=cursor)["issueLabels"]
            for row in page["nodes"]:
                if not row.get("team") or row["team"]["key"] == self.team:
                    yield row
            if not page["pageInfo"]["hasNextPage"]:
                break
            cursor = page["pageInfo"]["endCursor"]

    def labels(self):
        return sorted({row["name"] for row in self._label_nodes()})

    def _issue_row(self, row, **extra):
        uid = row["id"]
        issue_labels = normalize_labels([x.get("name") for x in (row.get("labels") or {}).get("nodes") or []])
        # Reserve the high half of JavaScript's safe integer range for Linear.
        number = (1 << 52) | int(hashlib.sha256(uid.encode()).hexdigest()[:13], 16)
        return dict(number=number, external_id=uid, external_source=self.source, identifier=row["identifier"],
                    title=row["title"], html_url=row["url"], body=row.get("description"),
                    user=self.user(row.get("creator")), created_at=row["createdAt"], updated_at=row["updatedAt"],
                    comments=True, labels=issue_labels, **extra)

    def issues(self, label):
        self._viewer()
        filters = dict(team={"key": {"eq": self.team}}, labels={"some": {"name": {"eq": label}}},
                       state={"type": {"nin": ["canceled", "completed"]}})
        fields = "id identifier title description url createdAt updatedAt creator{id displayName} labels{nodes{name}}"
        for row in self.pages("issues", fields, filter=filters):
            uid = row["id"]
            label_ids = {item["id"] for item in self.pages("labels", "id name", id=uid) if item["name"] == label}
            events = self.pages("history", "createdAt actorId addedLabelIds removedLabelIds", id=uid)
            latest = max((e for e in events if label_ids.intersection((e["addedLabelIds"] or []) +
                                                                     (e["removedLabelIds"] or []))),
                         key=lambda e: e["createdAt"], default=None)
            actor = self.users.get(latest["actorId"], "") if latest and label_ids.intersection(latest["addedLabelIds"] or []) else ""
            yield self._issue_row(row, label_actor=actor, label_id=latest["createdAt"] if actor else None)

    def create_issue(self, title, body, labels, marker):
        clean_title = (title or "").strip()[:255]
        if not clean_title or not (marker or "").strip():
            raise ValueError("Missing issue title or marker.")
        self._viewer()
        fields = "id identifier title description url createdAt updatedAt creator{id displayName} labels{nodes{name}}"
        filt = dict(team={"key": {"eq": self.team}}, description={"contains": marker})
        for row in self.pages("issues", fields, filter=filt):
            if marker in (row.get("description") or "") and (row.get("creator") or {}).get("id") == self.viewer:
                return self._issue_row(row)
        teams = self.query("query($key:String!){teams(filter:{key:{eq:$key}}){nodes{id}}}", key=self.team)["teams"]["nodes"]
        if not teams:
            raise RuntimeError("Linear team not found.")
        full = body if marker in (body or "") else (f"{body}\n\n{marker}" if body else marker)
        clean_labels = normalize_labels(labels or [])
        payload = dict(teamId=teams[0]["id"], title=clean_title, description=full)
        if clean_labels:
            wanted, by_name = {name.casefold() for name in clean_labels}, {}
            for row in self._label_nodes("id name"):
                k = row["name"].casefold()
                if k in wanted and (row.get("team") or k not in by_name):
                    by_name[k] = row["id"]
            if label_ids := [by_name[n.casefold()] for n in clean_labels if n.casefold() in by_name]:
                payload["labelIds"] = label_ids
        doc = "mutation($input:IssueCreateInput!){issueCreate(input:$input){success issue{" + fields + "}}}"
        result = self.query(doc, input=payload)["issueCreate"]
        if not result["success"] or not result.get("issue"):
            raise RuntimeError("Linear did not accept the issue.")
        return self._issue_row(result["issue"])

    def normalize(self, row, issue_id=None):
        author = dict(login=self.login, type="Bot") if self._factory_comment(row, issue_id) else self.user(row.get("user"))
        return dict(id=int(datetime.fromisoformat(row["createdAt"]).timestamp() * 1000000),
                    created_at=row["createdAt"], user=author, body=row["body"])

    def comments(self, uid):
        self._viewer()
        return [self.normalize(row, uid) for row in self.pages("comments", "id body createdAt user{id displayName}", id=uid)]

    def comment(self, uid, body, marker):
        existing, full = dedupe_comment(lambda: self.comments(uid), body, marker, self.login, True)
        if existing:
            return existing
        doc = """mutation($input:CommentCreateInput!){
          commentCreate(input:$input){success comment{id body createdAt user{id displayName}}}}"""
        payload = dict(issueId=uid, id=str(uuid5(NAMESPACE_URL, uid + marker)), body=full)
        result = self.query(doc, input=payload)["commentCreate"]
        if not result["success"]:
            raise RuntimeError("Linear did not accept the comment.")
        return self.normalize(result["comment"], uid)
