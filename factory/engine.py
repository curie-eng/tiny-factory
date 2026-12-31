"""Application service. Outside calls go through injected adapters."""
import hashlib
import logging
import re
import time
from .domain import (ACTIVE, epoch, extract_answer_lesson, generated_path, missing_setup, normalize_labels, normalize_review,
                     normalize_review_comment, project_pr, restore, review_comment_text, safe_path, select_steps,
                     thread as thread_messages, valid_model, validate_settings, view, workflow)
def now():
    return int(time.time())

def safe(text):
    return text.replace("<!--", "<!\u200b--").replace("@", "@\u200b")
def _check(condition, message):
    if not condition: raise ValueError(message)

_REPO = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
_IMAGE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*(?::[0-9]{1,5})?(?:/[A-Za-z0-9][A-Za-z0-9._-]*)*"
                    r"(?::[A-Za-z0-9_][A-Za-z0-9_.-]{0,127})?(?:@sha256:[0-9a-fA-F]{64})?")
_LESSON_STOP = set(("the and for with that this from into not are but use all any can when then than too its you your "
                     "our has have was were will would should could about after before while only also more most such some").split())

def set_starter(t, value):
    t.pop("started_by_id", None)
    if type(value) is int and 0 < value < 2**53: t["started_by_id"] = value

class Engine:
    def __init__(self, store, tracker, host, publisher, cluster, config, external=None, slack=False):
        self.ticket_source = "both"
        self.external, self.slack = external, bool(slack)
        self.slack_coalesce = max(0, int(config.get("TF_SLACK_COALESCE_SECONDS", "2")))
        self.public = str(config.get("TF_PUBLIC_URL", "") or "").strip().rstrip("/")
        self.store, self.tracker, self.host = store, tracker, host
        self.publisher, self.cluster = publisher, cluster
        self.repo = config["TF_REPO"]
        self.allowed = {s.strip().lower() for s in config.get("TF_ALLOWED_LOGINS", "").split(",") if s.strip()}
        model = config.get("TF_MODEL", "deepseek/deepseek-v4.1-flash")
        self.defaults = dict(
            repo=self.repo, labels=[config.get("TF_LABEL", "teeny-tiny")],
            repair_ci=False, repair_conflicts=False, max_concurrent=3, spend_limit_usd=5,
            auto_ci=True, auto_merge_level="off", check_timeout_s=600, step_timeout_s=900, default_model=model,
            people=[dict(github=name, chat="") for name in sorted(self.allowed)],
        )
        self.import_existing = config.get("TF_IMPORT_EXISTING") == "true"
        self.output = store.output
        self.revision = store.revision
        self._hosts = {}
    def repos(self):
        return self.store.repos()
    def upsert_repo(self, repo, agent_image="", labels=None):
        parts = repo.split("/") if isinstance(repo, str) else []
        _check(isinstance(repo, str) and _REPO.fullmatch(repo) and ".." not in repo
               and all(part not in (".", "..") for part in parts),
               "Enter a valid owner/repository name.")
        _check(isinstance(agent_image, str) and len(agent_image) <= 512
               and (not agent_image or _IMAGE.fullmatch(agent_image)),
               "Enter a valid container image reference.")
        labels = normalize_labels(labels)
        if repo.lower() == self.repo.lower(): labels = []
        if hasattr(self, "verify_repo"):
            verify = self.verify_repo
            _check(callable(verify), "Connect a code host before registering repositories.")
            verify(repo)
        else:
            _check(getattr(self, "host", None), "Connect a code host before registering repositories.")
        with self.store.lock(-8) as c:
            return self.store.upsert_repo(c, repo, agent_image, labels)
    def _for_repo(self, repo=None):
        if not repo or repo.lower() == self.repo.lower():
            return self.host, self.tracker, self.publisher
        if callable(getattr(self, "host_for", None)):
            return self.host_for(repo)
        raise ValueError("Multi-repo host factory is not configured.")
    def _repo_registered(self, c, repo):
        return (not repo or repo.lower() == self.repo.lower()
                or bool(self.store.repo_config(repo, c)))
    def _repo_labels(self, repo, settings, c=None):
        if not repo or repo.lower() == self.repo.lower():
            return settings["labels"]
        cfg = self.store.repo_config(repo, c)
        return (cfg.get("labels") if cfg else None) or settings["labels"]
    def delete_repo(self, repo):
        _check(isinstance(repo, str) and repo, "A repository is required.")
        _check(repo.lower() != self.repo.lower(), "The primary repository cannot be deleted.")
        with self.store.lock(-8) as c:
            found = bool(self.store.repo_config(repo, c))
            if found:
                nums = [t["number"] for t in self.store.tickets(c)
                        if t.get("repo", "").lower() == repo.lower()
                        and t.get("status") not in ("merged", "closed", "stopped")]
                with self.store.locks(nums) as locked:
                    for n, tc in locked:
                        t = self.store.ticket(tc, n)
                        if t.get("repo", "").lower() != repo.lower():
                            continue
                        if t.get("status") in ACTIVE or t.get("status") == "merging":
                            self._stop_removed(tc, t)
                            t.pop("approval", None)
                            self.save(tc, t)
                    found = self.store.delete_repo(c, repo)
                    self.store.delete_meta(c, *(f"{key}:{repo.lower()}" for key in
                                                ("synced", "workflow", "base", "commit_high_water")))
                    c.commit()
        if found: self._hosts.pop(repo.lower(), None)
        return found
    def _stop_removed(self, c, t):
        self._cancel_job(c, t)
        t.pop("resume", None)
        t.update(status="stopped", summary="Repository removed.", failure="Repository removed.",
                 ended_at=now(), updated_at=now())
    def save(self, c, t):
        if t.get("kind") == "eval":
            self.store.save(c, t)
            return
        old = self.store.ticket(c, t["number"]) if self.slack else None
        self.store.save(c, t)
        if self.slack:
            self._sync_slack(c, t, old)
    def _slack_update(self, c, n, run, payload, urgent, coalesce):
        channel, thread_ts = self.store.slack_thread(c, n)
        digest = hashlib.sha256(repr(sorted(payload.items())).encode()).hexdigest()
        self.store.upsert_slack_run(c, n, run, channel, thread_ts, payload, digest, urgent, coalesce)

    def _slack_header(self, t, n, status, **extra):
        issue_no = t.get("issue_number", n)
        reference = t.get("identifier") or (
            f"{t['repo']}#{issue_no}" if t.get("repo") and t["repo"].lower() != self.repo.lower() else f"#{issue_no}")
        return dict(ticket=n, reference=reference, title=t.get("title", ""), status=status, started_by=t.get("started_by", ""),
                    ticket_url=t.get("ticket_url", ""), pr_number=t.get("pr_number"), pr_url=t.get("pr_url", ""), **extra)

    def _sync_slack(self, c, t, old=None):
        n = t["number"]
        _, thread_ts = self.store.slack_thread(c, n)
        if not thread_ts and old and old["status"] == t["status"] and t["status"] not in ACTIVE and old.get("ci") == t.get("ci"):
            return
        if t.get("run", 0) == 0 and t.get("status") != "queued" and not thread_ts:
            return
        run = t.get("run", 0) + 1 if t.get("status") == "queued" else max(t.get("run", 0), 1)
        waiting = t["status"] == "running" and not self.store.contacts(c).get(n, True)
        steps = [dict(name=s["name"], state="pending" if waiting and s["state"] == "live" else s["state"]) for s in t.get("steps", [])]
        if t["status"] == "queued" or waiting:
            activity = "Waiting for worker contact." if waiting else "Paused" if self.store.get("paused", c=c) else "Waiting for worker slot"
        elif t["status"] in ("running", "publishing"):
            live = next((s["name"] for s in steps if s["state"] == "live"), "")
            activity = self.store.activity(c, n) or (f"Working on {live}" if live else "Starting worker")
        else:
            activity = ""
        payload = self._slack_header(
            t, n, "queued" if waiting else t["status"], run=run, steps=steps, activity=activity,
            summary=t.get("summary", ""), question=t.get("question", ""), failure=t.get("failure", ""),
            ci=t.get("ci", "none"), ci_url=t.get("ci_url", ""), cost_usd=round(float(t.get("cost_usd") or 0), 4))
        urgent = not old or old.get("status") != t["status"] or old.get("ci") != t.get("ci") or t["status"] not in ACTIVE
        self._slack_update(c, n, run, payload, urgent, self.slack_coalesce)
    def _external_match(self, t):
        return bool(self.external and getattr(self.external, "source", None) == t.get("external_source"))
    def _source_tracker(self, source=None):
        src = source or self.ticket_source
        return self.external if src in ("linear", "jira") else self.tracker
    def _require_external(self, t, external=None):
        ext = external or self.external
        if not ext or getattr(ext, "source", None) != t.get("external_source"):
            raise ValueError("External ticket tracker is disconnected.")
        return ext

    def _post_comment(self, t, target, body, marker, token=None, tracker=None):
        if t.get("external_id"): return self._require_external(t).comment(t["external_id"], body, marker)
        tracker = tracker or self._for_repo(t.get("repo"))[1]
        _check(tracker, "Ticket tracker is disconnected.")
        return tracker.comment(target, body, marker, token)
    def _pickup(self, t, run):
        if t.get("kind") == "eval":
            return
        try:
            tracker = (self._require_external(t) if t.get("external_id")
                       else self._for_repo(t.get("repo"))[1])
            if not callable(getattr(tracker, "comment", None)):
                return
            marker = f"<!-- tf:pickup:{run} -->"
            link = f" Track progress: {self.public}/t/{t['number']}" if self.public else ""
            body = f"{marker}\nPicked up by Tiny Factory (run {run}).{link}"
            self._post_comment(t, t.get("issue_number", t["number"]), body, marker, tracker=tracker)
        except Exception as exc:
            logging.getLogger(__name__).warning("Pickup comment failed for ticket %s: %s", t.get("number"), type(exc).__name__)
    def _issue_ticket(self, issue, repo=None, number=None):
        ticket = dict(number=number if number is not None else issue["number"], title=issue["title"],
                      body=issue.get("body") or "", created_at=epoch(issue["created_at"]),
                      ticket_url=issue["html_url"], labels=normalize_labels(issue.get("labels") or []))
        if repo:
            ticket.update(repo=repo, issue_number=issue["number"])
        if issue.get("external_id"):
            ticket.update(external_id=issue["external_id"], external_source=issue.get("external_source"), identifier=issue["identifier"])
        return ticket

    def _cancel_job(self, c, t):
        job = self.store.job(c, t["number"])
        if job and self.cluster:
            self.cluster.delete(job["id"], job["attempt"])
        self.store.cancel(c, t["number"])

    def _comment_reply(self, t, number, login, text, identity, token=None):
        issue_no = t.get("issue_number", number)
        host, tracker, _ = self._for_repo(t.get("repo"))
        marker = f"<!-- tf:{'answer' if token else 'local'}:{identity} -->"
        body = text if token else f"local:{safe(login)}\n{safe(text)}"
        if t.get("external_id"):
            marker = f"<!-- tf:local:{identity} -->"
            body = f"{safe(login)}\n{safe(text)}"
        target = (t.get("pr_number") or issue_no) if tracker is host else issue_no
        reply = self._post_comment(t, target, body, marker, token, tracker=tracker)
        t.setdefault("messages", []).append(dict(at=now(), who="person", name=login, text=text))
        t["sent"] = (t.get("sent", []) + [identity])[-100:]
        t["last_comment"] = max(t.get("last_comment", 0), reply["id"])

    def _find_intake_ticket(self, c, event_key):
        return next((t for t in self.store.tickets(c) if t.get("intake_key") == event_key), None)

    def intake(self, source, external_id, title, body, actor, labels=None, mode="triage", thread=None, repo=None):
        if repo is not None and not isinstance(repo, str):
            raise ValueError("Enter a valid repository.")
        source = str(source or "").strip().lower()
        external_id = str(external_id or "").strip()
        lines = [line.strip() for line in str(title or "").splitlines() if line.strip()]
        clean_title = (lines[0] if lines else "")[:120]
        mode = str(mode or "triage").strip().lower()
        _check(re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", source), "Enter a valid intake source slug.")
        _check(external_id and len(external_id) <= 200 and "\n" not in external_id and "-->" not in external_id,
               "Enter a valid external ID.")
        _check(clean_title, "Enter a ticket title.")
        _check(mode in ("triage", "queue"), "Mode must be triage or queue.")
        actor = str(actor or source).strip()[:100]
        canonical = self.repo
        if repo is not None and repo.strip() and repo.lower() != self.repo.lower():
            cfg = self.store.repo_config(repo)
            if not cfg:
                raise ValueError("Repository is not registered.")
            canonical = cfg["repo"]
        if canonical.lower() != self.repo.lower() and self.ticket_source in ("linear", "jira"):
            raise ValueError("Secondary repository intake requires GitHub Issues.")
        event_key = (f"intake:{source}:{external_id}" if canonical.lower() == self.repo.lower()
                     else f"intake:{canonical.lower()}:{source}:{external_id}")
        lock_key = -((int(hashlib.sha256(event_key.encode()).hexdigest()[:15], 16) % (2**62 - 100)) + 100)
        with self.store.lock(lock_key) as c:
            if not self._repo_registered(c, canonical):
                raise ValueError("Repository is not registered.")
            if self.store.was_delivered(c, event_key):
                existing = self._find_intake_ticket(c, event_key)
                return dict(created=False, duplicate=True, ticket=view(existing) if existing else None)
            settings = self.settings(c)
            chosen_labels = normalize_labels(labels) if labels else self._repo_labels(canonical, settings, c)[:1]
            marker = f"<!-- tf:intake:{source}:{external_id} -->"
            creator = self._source_tracker() if canonical.lower() == self.repo.lower() else self._for_repo(canonical)[1]
            _check(creator and hasattr(creator, "create_issue"), "The configured ticket source cannot create tickets.")
            issue = creator.create_issue(clean_title, str(body or "").strip(), chosen_labels, marker)
        if not self._repo_registered(None, canonical):
            raise ValueError("Repository is not registered.")
        n = self.store.resolve_ticket(self.repo, canonical, issue["number"])
        with self.store.lock(n) as c:
            if not self._repo_registered(c, canonical):
                raise ValueError("Repository is not registered.")
            if not self.store.delivered(c, event_key):
                existing = self._find_intake_ticket(c, event_key) or self.store.ticket(c, n)
                return dict(created=False, duplicate=True, ticket=view(existing) if existing else None)
            t = self.store.ticket(c, n)
            if not t:
                t = dict(self._issue_ticket(issue, canonical, n), started_by=actor, run=0, updated_at=now(), status="no_pr",
                         summary="", messages=thread_messages(issue, [], creator.login),
                         intake_key=event_key, intake_source=source)
            if thread:
                self.store.bind_slack_thread(c, thread[0], thread[1], n)
            if mode == "queue":
                self.queue(c, t, actor, str(body or "").strip())
            else:
                question = f"Incoming {source} intake ready for triage.\n\n1. **Approve and queue (Recommended)**\n2. Dismiss"
                t.update(status="question", question=question, summary="", intake_triage=True,
                         intake_key=event_key, intake_source=source, updated_at=now())
            self.save(c, t)
            return dict(created=True, duplicate=False, ticket=view(t))

    def handle_slack(self, msg):
        settings = self.settings()
        allowed = self.allowed & {p["github"].lower() for p in settings["people"]}
        login, channel, ts = (msg.get("login") or "").strip(), msg.get("channel", ""), msg.get("ts", "")
        thread_ts, text = msg.get("thread_ts") or "", (msg.get("text") or "").strip()
        if not login or login.lower() not in allowed or not channel or not ts or not text: return None
        event_key = f"slack:{channel}:{ts}"
        ticket_num = self.store.slack_ticket(channel, thread_ts) if thread_ts else None
        if ticket_num:
            with self.store.lock(ticket_num) as c:
                if not self.store.delivered(c, event_key): return None
                t = self.store.ticket(c, ticket_num)
                if not t or (t.get("external_id") and not self._external_match(t)): return None
                if not self._repo_registered(c, t.get("repo")):
                    return None
                v = view(t)
                if t["status"] == "failed" and text.casefold() == "retry":
                    self.change(c, t, "retry", {}, login, None, "slack", event_key)
                elif v["can_answer"] or v["can_message"]:
                    cmd = "answer" if v["can_answer"] else "message"
                    self.change(c, t, cmd, {"id": event_key, "text": text}, login, None, "slack", event_key)
                elif t["status"] not in ("merged", "closed", "merging"):
                    identity = hashlib.sha256(f"{login}:{ticket_num}:{event_key}".encode()).hexdigest()
                    self._comment_reply(t, ticket_num, login, text, identity)
                t["updated_at"] = now()
                self.save(c, t)
                return ticket_num
        if not msg.get("mentioned"): return None
        context = msg.get("context")
        if context is None and thread_ts and (bot := getattr(self, "slack_bot", None)):
            context = bot.thread_context(channel, thread_ts, exclude_ts=ts)
        lines = [line.strip() for line in text.splitlines() if line.strip()]
        title = (lines[0] if lines else "Slack request")[:120]
        body = f"{safe(login)}\n{safe(text)}"
        if context and (quoted := "\n".join(safe(line) for line in context[-15:] if str(line).strip())):
            body += f"\n\nThread context:\n{quoted}"
        result = self.intake("slack", f"{channel}:{ts}", title, body, login, mode="queue",
                             thread=(channel, thread_ts or ts))
        return result["ticket"]["number"] if result["created"] else None

    def label_options(self, c=None, saved=None):
        source = self.ticket_source if self.ticket_source in ("linear", "jira") else "github"
        tracker = self._source_tracker(source)
        _check(tracker, "Connect the ticket source first.")
        return dict(source=source, labels=tracker.labels(), selected=self.settings(c, saved)["labels"])

    def settings(self, c=None, saved=None):
        saved = self.store.get("settings", {}, c=c) if saved is None else saved
        settings = {k: saved.get(k, v) for k, v in self.defaults.items()}
        settings["labels"] = saved.get("start_labels", {}).get(self.ticket_source, self.defaults["labels"])
        settings["workflow"] = self.store.get("workflow", "", c=c)
        provider = getattr(self, "providers", None)
        version, model = provider.model_config(c) if provider else (None, None)
        settings["model_provider"] = bool(model)
        if model and model.get("model"):
            settings["default_model"] = model["model"]
        sig = (settings["workflow"], settings["default_model"], version if model else None)
        settings["workflow_revision"] = hashlib.sha256(repr(sig).encode()).hexdigest()
        try: settings["workflow_steps"] = workflow(settings["workflow"])["steps"][:-1]
        except ValueError as e: settings["workflow_error"] = str(e)
        return settings

    def _north_star(self, tickets):
        eval_ids = {t["number"] for t in self.store.tickets() if t.get("kind") == "eval"}
        events = [e for e in self.store.decisions() if e.get("ticket") not in eval_ids]
        data_of = lambda e: e.get("data") or {}
        rate = lambda num, den: num / den if den else 0.0
        decisions = sum(e["kind"] in ("answer", "retry", "review", "merge", "close") for e in events)
        merged = {t["number"] for t in tickets if t.get("status") == "merged"} | {e["ticket"] for e in events if e["kind"] in ("merge", "auto_merge")}
        stopped = {t["number"] for t in tickets if t.get("status") in ("stopped", "no_pr")} | {e["ticket"] for e in events if e["kind"] in ("stopped", "no_pr")}
        key_of = lambda e: e["ticket"] or data_of(e).get("pr_number")
        shadows = {key_of(e): e["id"] for e in events if e["kind"] == "shadow" and data_of(e).get("would_auto_merge")}
        outcomes = {key_of(e): e["kind"] for e in events if e["kind"] in ("merge", "close")}
        streak = 0
        for key in sorted(shadows, key=shadows.get, reverse=True):
            if key not in outcomes: continue
            if outcomes[key] != "merge": break
            streak += 1
        ci = [data_of(e) for e in events if e["kind"] == "ci_result"]
        ci_ok = sum(bool(d.get("first_try")) and bool(d["passed"] if "passed" in d else d.get("status") == "passed") for d in ci)
        prs_for = lambda kinds: {data_of(e).get("pr_number") for e in events if e["kind"] in kinds} - {None}
        reviewed, revised = prs_for(("review", "review_revision")), prs_for(("review_revision",))
        by_number = {t["number"]: t for t in tickets}
        costs = [sum(s) if (s := [float(data_of(e)["spend"]) for e in events if e.get("ticket") == n and isinstance(data_of(e).get("spend"), (int, float))])
                 else float((by_number.get(n) or {}).get("cost_usd") or 0) for n in merged]
        return dict(decisions=decisions, merged_prs=len(merged), decisions_per_merged_pr=rate(decisions, len(merged)),
                    stopped_declined=len(stopped), shadow_agreement_streak=streak,
                    circuit_breaker="tripped" if self.store.get("circuit_breaker") else "clear",
                    first_try_ci_pass_rate=rate(ci_ok, len(ci)),
                    auto_repair_count=sum(e["kind"] == "auto_repair" for e in events),
                    review_revision_rate=rate(len(revised & reviewed), len(reviewed)),
                    cost_per_merged_pr=rate(sum(costs), len(merged)))

    def state(self):
        contacts, can_reopen = self.store.contacts(), getattr(self.host, "can_reopen", True)
        ext_src = getattr(self.external, "source", "")
        tickets = [t for t in self.store.tickets() if t.get("kind") != "eval"]
        p = getattr(self, "providers", None)
        try: missing = missing_setup(p.status()) if p else []
        except (AttributeError, KeyError): missing = ["tickets", "code", "model"]
        return dict(repo=self.repo, now=now(), base_branch=self.store.get("base", "main"),
                    paused=self.store.get("paused", False),
                    sync_delayed=(self.store.get("failures", 0) >= 3
                                  or bool(self.external and self.store.get(f"external_delayed:{ext_src}"))),
                    auto_merge_level=self.settings()["auto_merge_level"],
                    missing_setup=missing, north_star=self._north_star(tickets),
                    tickets=[view(t, t.get("status") == "running" and not contacts.get(t["number"], True), can_reopen)
                             for t in tickets])
    def _log(self, c, kind, key, n, interface="engine", actor="factory", data=None):
        return self.store.record_decision(c, kind, key, n, interface, actor, data, now())

    def _complete_steps(self, t, all_steps=False):
        for step in t.get("steps", []):
            if all_steps or step["state"] == "live": step["state"] = "done"

    def _reset_closed_pr(self, t):
        for key in ("pr_number", "pr_url", "branch", "head_sha", "conflict", "ci", "ci_url", "behind",
                    "mergeable", "resume", "auto_repairs", "approval", "prior_impact", "first_published_sha"):
            t.pop(key, None)

    def action(self, cmd, number, fields, login, token=None, github_id=None):
        with self.store.lock(number or 0) as c:
            if cmd in ("pause", "resume"):
                self.store.put(c, "paused", cmd == "pause")
            elif cmd == "settings":
                self.store.model_lock(c)
                saved = self.store.get("settings", {}, c=c)
                s = self.settings(c, saved)
                problem = validate_settings(fields)
                if problem:
                    raise ValueError(problem[1])
                maximum = int(fields.get("max_concurrent", s["max_concurrent"]))
                if "default_model" in fields and fields.get("workflow_revision") != s["workflow_revision"]:
                    raise ValueError("Workflow changed. Reload Admin before saving.")
                old_default = s["default_model"]
                if "default_model" in fields:
                    s["default_model"] = fields["default_model"].strip()
                if not valid_model(s["default_model"]):
                    raise ValueError("Enter a default model name.")
                if s["model_provider"] and s["default_model"] != old_default:
                    provider = getattr(self, "providers", None)
                    if provider:
                        provider.set_model(c, s["default_model"])
                s["start_labels"] = saved.get("start_labels", {})
                if "labels" in fields:
                    options, labels = self.label_options(c, saved), fields["labels"]
                    if (fields.get("label_source") != options["source"] or not isinstance(labels, list) or not labels
                            or not all(isinstance(v, str) and v in options["labels"] for v in labels)):
                        raise ValueError("Choose labels from the current ticket source.")
                    s["start_labels"][self.ticket_source] = list(dict.fromkeys(labels))
                s.pop("labels")
                for flag in ("repair_ci", "repair_conflicts"):
                    if flag in fields: s[flag] = fields[flag] == "true"
                if "people" in fields:
                    s["people"] = [dict(github=p[0].strip(), chat=p[2].strip())
                                   for row in fields["people"].splitlines() if row.strip() and (p := row.partition(","))]
                for key in ("check_timeout_s", "step_timeout_s"):
                    if key in fields: s[key] = int(str(fields[key]).strip())
                s.update(max_concurrent=maximum, spend_limit_usd=float(fields.get("spend_limit_usd", s["spend_limit_usd"])),
                         auto_ci=fields.get("auto_ci", str(s["auto_ci"])).lower() == "true")
                if "auto_merge_level" in fields: s["auto_merge_level"] = fields["auto_merge_level"].strip()
                _check(s.get("auto_merge_level", "off") in ("off", "shadow", "low", "low_medium"),
                       "Choose off, shadow, low or low_medium for auto-merge.")
                self.store.put(c, "dirty", time.time())
                self.store.put(c, "settings", {k: v for k, v in s.items() if not k.startswith("workflow")})
            elif cmd in ("dismiss", "undo"):
                self.store.dismiss(c, fields["tickets"], cmd == "dismiss")
            else:
                t = self.store.ticket(c, number)
                _check(t, "Ticket not found.")
                self.change(c, t, cmd, fields, login, token, github_id=github_id)
                t["updated_at"] = now()
                self.save(c, t)
                host = self._for_repo(t.get("repo"))[0] if self._repo_registered(c, t.get("repo")) else self.host
                return {"ticket": view(t, can_reopen=getattr(host, "can_reopen", True))}
        return {}

    def change(self, c, t, cmd, fields, login, token, interface="web", source_key="", github_id=None):
        n, pr, sha = t["number"], t.get("pr_number"), fields.get("sha", "")
        registered = self._repo_registered(c, t.get("repo"))
        if not registered and cmd not in ("stop", "cancel_merge"):
            raise ValueError("Repository is no longer registered.")
        host = self._for_repo(t.get("repo"))[0] if registered else self.host
        issue_no = t.get("issue_number", n)
        if cmd in ("message", "answer"):
            body, key = fields.get("text", "").strip(), str(fields.get("id", ""))
            _check(body and len(body) <= 50000 and key, "Enter a message and try again.")
            identity = hashlib.sha256(f"{login}:{n}:{key}".encode()).hexdigest()
            if identity in t.get("sent", []): return
            _check(view(t)["can_" + cmd], "Refresh the ticket before replying.")
            closed = t["status"] == "closed"
            if closed: self._reset_closed_pr(t)
            self._comment_reply(t, issue_no, login, body, identity, token)
            if cmd == "answer":
                self._log(c, "answer", f"decision:answer:{interface}:{n}:{identity}", n, interface, login, {"text": body[:500]})
                if lesson := extract_answer_lesson(body):
                    self._append_lessons([lesson], n, "answer", repo=t.get("repo") or self.repo)
            if cmd == "answer" and t.get("intake_triage") and re.match(r"^(?:2\b|dismiss\b|close\b|skip\b|ignore\b)", body, re.I):
                t.pop("intake_triage", None)
                t.update(status="stopped", summary="Intake dismissed.", question="", dismissed=True, ended_at=now())
                return
            t.pop("intake_triage", None)
            self.queue(c, t, login, body, "message" if cmd == "message" and not closed else "work", github_id=github_id)
        elif cmd == "stop" and t["status"] in ACTIVE:
            self._cancel_job(c, t)
            t.pop("resume", None)
            t.update(status="stopped", ended_at=now())
        elif cmd == "retry" and view(t)["can_retry"]:
            closed = t["status"] == "closed"
            if closed: self._reset_closed_pr(t)
            self.queue(c, t, login, t.get("request", ""), "work" if closed else t.get("kind", "work"), github_id=github_id)
            self._log(c, "retry", f"decision:retry:{interface}:{n}:{source_key or now()}", n, interface, login)
        elif cmd == "cancel_merge" and t["status"] == "merging" and sha == t["head_sha"]:
            t.pop("approval")
            t.update(status="waiting_ci")
        elif pr and cmd == "reopen" and view(t, can_reopen=getattr(host, "can_reopen", True))["can_reopen"]:
            host.reopen(pr)
            project_pr(t, host.pr(pr))
        elif pr and view(t)["can_close"]:
            if cmd == "run_ci":
                host.rerun(pr, t["head_sha"])
                return t.update(ci="running", status="waiting_ci")
            current = host.pr(pr)
            _check(current["head"]["sha"] == sha and current["state"] == "open" and sha, "The branch changed. Review it again.")
            project_pr(t, current)
            base_ref = current["base"]["ref"]
            if cmd == "close":
                host.close(pr, sha)
                t.pop("resume", None)
                t["status"] = "closed"
                self._log(c, "close", f"decision:close:{interface}:{n}:{pr}:{sha}", n, interface, login,
                          dict(pr_number=pr, head_sha=sha, base=base_ref))
            elif cmd == "merge" and view(t)["can_merge"]:
                if current["ci"] == "running":
                    t.update(status="merging", approval=dict(sha=sha, actor=login, pr=pr, base=base_ref, at=now()))
                else:
                    host.merge(pr, sha, base=base_ref)
                    t.update(status="merged", merged_by=login)
                self._log(c, "merge", f"decision:merge:{interface}:{n}:{pr}:{sha}", n, interface, login,
                          dict(pr_number=pr, head_sha=sha, base=base_ref))
            elif cmd == "fix_conflict" and view(t)["can_fix_conflict"]:
                self.queue(c, t, login, "Resolve the conflict and keep both sides' changes.", "conflict", github_id=github_id)
            else: raise ValueError("Check the current pull request before continuing.")
        else: raise ValueError("This action is no longer available.")

    def queue(self, c, t, actor, request="", kind="work", github_id=None):
        self.store.model_lock(c)
        t.pop("unconfirmed", None)
        set_starter(t, github_id)
        values = {"prior_question": str(t.get("question") or "").strip(),
                  "prior_summary": str(t.get("summary") or t.get("plan") or "").strip()}
        ctx = {key: value for key, value in values.items() if value}
        if messages := [dict(m, text=str(m.get("text") or "")[:1000]) for m in (t.get("messages") or [])[-10:]]:
            ctx["recent_messages"] = messages
        if not (ctx.get("prior_question") or ctx.get("prior_summary") or t.get("run", 0) > 0 or kind == "message"):
            ctx = {}
        for key in ("prior_question", "prior_summary", "recent_messages"):
            t.pop(key, None)
        prior = [x for x in (t.pop("prior_impact", None), t.get("impact")) if x in ("low", "medium", "high")]
        if t.get("pr_number") and prior: t["prior_impact"] = max(prior, key=("low", "medium", "high").index)
        for key in ("impact", "impact_reasons", "review"):
            t.pop(key, None)
        t.update(ctx, status="queued", started_by=actor, request=request, kind=kind, dismissed=False,
                 summary="", question="", failure="", started_at=None, ended_at=0, updated_at=now())

    def _eval_enabled(self, value):
        return value.strip().lower() in ("true", "1", "yes", "on") if isinstance(value, str) else bool(value)

    def _eval_number(self, value, message):
        try: return int(value)
        except (TypeError, ValueError): raise ValueError(message) from None

    def _eval_held_out(self, value):
        _check(isinstance(value, dict), "held_out_files must be an object.")
        for path, content in value.items():
            try: _check(not generated_path(safe_path(path)), "")
            except ValueError: raise ValueError(f"Unsafe held-out path: {path!r}") from None
            _check(isinstance(content, str) and re.fullmatch(
                r"(?:[A-Za-z0-9+/]{4})*(?:[A-Za-z0-9+/]{2}==|[A-Za-z0-9+/]{3}=)?", content) is not None,
                f"Invalid base64 content for held-out path: {path}")
        return dict(value)
    def _eval_fields(self, t, result, status, cost):
        expected = (t.get("eval") or {}).get("expected_outcome") or "pr"
        ended = now()
        t.update(status=status, outcome_ok=status == expected, ended_at=ended, updated_at=ended,
                 repo_check_passed=bool(result.get("repo_check_passed")), held_out_passed=bool(result.get("held_out_passed")),
                 changed_files=int(result.get("changed_files") or 0), changed_lines=int(result.get("changed_lines") or 0),
                 impact=result.get("impact"), review=result.get("review"), cost_usd=cost,
                 duration_s=max(0, ended - int(t.get("started_at") or ended)))

    def _find_by_id(self, c, store_key, item_id, message):
        items = self.store.get(store_key, [], c=c)
        item = next((x for x in items if x.get("id") == item_id), None)
        _check(item, message)
        return items, item

    def _next_id(self, items):
        return max((x.get("id", 0) for x in items), default=0) + 1

    def _lesson_text(self, value, limit=240):
        return " ".join(str(value or "").split())[:limit]
    def _lesson_tokens(self, text):
        return {w for w in re.findall(r"[a-z0-9]+", self._lesson_text(text).casefold()) if len(w) >= 3 and w not in _LESSON_STOP}
    def _lesson_match(self, lessons, text, skip=None, repo=None, statuses=("pending", "promoted")):
        key, norm, tokens = (repo or self.repo).lower(), self._lesson_text(text).casefold(), self._lesson_tokens(text)
        for x in lessons:
            if x is skip or x.get("status") not in statuses or (x.get("repo") or self.repo).lower() != key:
                continue
            other = self._lesson_text(x.get("text"))
            if other.casefold() == norm or (tokens and (t := self._lesson_tokens(other)) and len(tokens & t) / len(tokens | t) >= 0.5):
                return x
        return None
    def _lesson_new(self, lessons, text, ticket, source, target_step="", repo=None):
        return dict(id=self._next_id(lessons), ticket=ticket, repo=repo or self.repo, source=source, text=text,
                    target_step=self._lesson_text(target_step, 120), status="pending", count=1, tickets=[ticket] if ticket is not None else [],
                    issue_number=None, issue_url=None, created_at=(at := now()), updated_at=at)
    def lessons(self):
        with self.store.lock(-6) as c: return self.store.get("workflow_lessons", [], c=c)
    def _append_lessons(self, items, ticket, source, repo=None):
        cleaned = [x for x in map(self._lesson_text, items or []) if x]
        if not cleaned: return
        with self.store.lock(-6) as c:
            repo = ((self.store.ticket(c, ticket) or {}).get("repo") if repo is None and ticket else repo) or self.repo
            lessons = self.store.get("workflow_lessons", [], c=c)
            for text in cleaned:
                if (match := self._lesson_match(lessons, text, repo=repo)) and match.get("status") == "pending":
                    match["count"], tickets = match.get("count", 1) + 1, match.setdefault("tickets", [])
                    if ticket is not None and ticket not in tickets: tickets.append(ticket)
                    match["updated_at"] = now()
                elif not match:
                    lessons.append(self._lesson_new(lessons, text, ticket, source, repo=repo))
            self.store.put(c, "workflow_lessons", lessons)
    def _valid_lesson_text(self, lessons, raw, skip=None, repo=None):
        _check(text := self._lesson_text(raw), "A lesson is required.")
        _check(self._lesson_match(lessons, text, skip, repo) is None, "That lesson is already queued.")
        return text
    def create_lesson(self, fields, login=""):
        with self.store.lock(-6) as c:
            lessons = self.store.get("workflow_lessons", [], c=c)
            ticket = self._eval_number(fields.get("ticket"), "Invalid ticket number.") if fields.get("ticket") not in (None, "") else None
            _check(ticket is None or ticket > 0, "Invalid ticket number.")
            repo = ((self.store.ticket(c, ticket) or {}).get("repo") if ticket is not None else None) or self.repo
            text = self._valid_lesson_text(lessons, fields.get("text"), repo=repo)
            source = fields.get("source") if fields.get("source") in ("review", "manual") else "manual"
            lesson = self._lesson_new(lessons, text, ticket, source, fields.get("target_step"), repo=repo)
            self.store.put(c, "workflow_lessons", lessons + [lesson])
            return lesson
    def update_lesson(self, lesson_id, fields, login=""):
        with self.store.lock(-6) as c:
            lessons, lesson = self._find_by_id(c, "workflow_lessons", lesson_id, "Lesson not found.")
            if "text" in fields:
                lesson["text"] = self._valid_lesson_text(lessons, fields.get("text"), lesson, repo=lesson.get("repo"))
            if "target_step" in fields: lesson["target_step"] = self._lesson_text(fields.get("target_step"), 120)
            if "status" in fields:
                _check(fields.get("status") == "dismissed", "Invalid status.")
                lesson["status"] = "dismissed"
            lesson["updated_at"] = now()
            self.store.put(c, "workflow_lessons", lessons)
            return lesson
    def _lesson_labels(self, repo, c, label=""):
        configured = self._repo_labels(repo, self.settings(c), c)
        if label not in ("", None):
            _check(isinstance(label, str) and label.strip() and (not configured or label.strip() in configured), "Invalid label.")
            return [label.strip()]
        return [chosen] if (chosen := next((x for x in configured if str(x).casefold() != "bug"), None)) else configured[:1]
    def promote_lessons(self, lesson_ids, login="", label=""):
        _check(ids := list(dict.fromkeys(lesson_ids)), "Choose at least one lesson.")
        with self.store.lock(-6) as c:
            by_id = {x.get("id"): x for x in self.store.get("workflow_lessons", [], c=c)}
            selected = [by_id.get(i) for i in ids]
            _check(all(selected), "Lesson not found.")
            _check(all(x.get("status") != "dismissed" for x in selected), "Dismissed lessons cannot be promoted.")
            repo = selected[0].get("repo") or self.repo
            _check(all((x.get("repo") or self.repo).lower() == repo.lower() for x in selected), "Lessons must share a repository.")
            _check(self._repo_registered(c, repo), "Repository is no longer registered.")
            if all(x.get("status") == "promoted" and x.get("issue_number") for x in selected): return selected
            _check(all(x.get("status") == "pending" for x in selected), "Some lessons are already promoted.")
            labels = self._lesson_labels(repo, c, label)
            creator = self._source_tracker() if repo.lower() == self.repo.lower() else self._for_repo(repo)[1]
            _check(creator and hasattr(creator, "create_issue"), "The configured ticket source cannot create tickets.")
        parts = [f"Lesson: {safe(x['text'])}\nTarget step: {safe(x.get('target_step') or 'any')}" for x in selected]
        body = "Add workflow lessons to tiny-factory.yaml.\n\n" + "\n\n".join(parts) + "\n\nUpdate tiny-factory.yaml and open a PR."
        title = (("Add workflow lessons: " if len(ids) > 1 else "Add workflow lesson: ") + "; ".join(x["text"] for x in selected))[:180]
        issue = creator.create_issue(title, body, labels, "<!-- tf:lesson:" + ",".join(str(i) for i in ids) + " -->")
        with self.store.lock(-6) as c:
            by_id = {x.get("id"): x for x in self.store.get("workflow_lessons", [], c=c)}
            _check(self._repo_registered(c, repo), "Repository is no longer registered.")
            _check(all(by_id.get(i) and by_id[i].get("status") == "pending" for i in ids), "Some lessons are already promoted.")
            for i in ids:
                by_id[i].update(status="promoted", issue_number=issue.get("number"),
                                issue_url=issue.get("html_url") or issue.get("url") or "", updated_at=now())
            self.store.put(c, "workflow_lessons", list(by_id.values()))
            return [by_id[i] for i in ids]
    def promote_lesson(self, lesson_id, login="", label=""):
        return self.promote_lessons([lesson_id], login, label)[0]

    def eval_case(self, fields, login=""):
        with self.store.lock(-6) as c:
            raw_number = fields.get("ticket") or fields.get("number") or fields.get("ticket_number")
            num = self._eval_number(raw_number, "A ticket number is required.")
            t = self.store.ticket(c, num)
            _check(t and t.get("kind") != "eval", "Ticket not found.")
            if (t.get("repo") or self.repo).lower() != self.repo.lower():
                raise ValueError("Eval cases are only supported for the primary repository.")
            pull = self.host.pr(t["pr_number"]) if t.get("pr_number") else {}
            branch = t.get("branch") or f"teeny-tiny/{num}-{time.time_ns() // 1000}"
            requested_base = str(fields.get("base_sha") or "")
            _check(not requested_base or re.fullmatch("[a-f0-9]{40}", requested_base), "Invalid base commit.")
            base_sha, held = self.publisher.pin_base(num, branch, pull, base_sha=requested_base or None)
            status = t.get("status", "")
            prompt = fields.get("prompt") or f"{t.get('title', '')}\n\n{t.get('body', '')}".strip()
            expected = fields.get("expected_outcome") or (
                "pr" if status in ("merged", "pr_open", "waiting_ci", "merging") else status or "pr"
            )
            held_in = self._eval_held_out(fields.get("held_out_files", held))
            cases, at = self.store.get("eval_cases", [], c=c), now()
            case = {"id": self._next_id(cases), "ticket": num, "base_sha": base_sha, "prompt": str(prompt),
                    "expected_outcome": str(expected), "check_override": str(fields.get("check_override") or ""),
                    "held_out_files": held_in, "enabled": self._eval_enabled(fields.get("enabled", True)),
                    "created_at": at, "updated_at": at}
            self.store.put(c, "eval_cases", cases + [case])
            return case

    def update_eval_case(self, case_id, fields, login=""):
        with self.store.lock(-6) as c:
            cases, case = self._find_by_id(c, "eval_cases", case_id, "Eval case not found.")
            case.update({key: str(fields[key] or "") for key in ("prompt", "expected_outcome", "check_override") if key in fields})
            if "held_out_files" in fields:
                case["held_out_files"] = self._eval_held_out(fields["held_out_files"])
            case["enabled"] = self._eval_enabled(fields["enabled"]) if "enabled" in fields else case.get("enabled", True)
            case["updated_at"] = now()
            self.store.put(c, "eval_cases", cases)
            return case

    def eval_suites(self):
        with self.store.lock(-6) as c:
            return self.store.get("eval_suites", [], c=c)

    def eval_suite(self, fields, login=""):
        with self.store.lock(-6) as c:
            cases = self.store.get("eval_cases", [], c=c)
            suites = self.store.get("eval_suites", [], c=c)
            by_id = {x["id"]: x for x in cases}
            raw_ids = fields.get("cases", fields.get("case_ids"))
            raw_ids = [x.strip() for x in raw_ids.split(",") if x.strip()] if isinstance(raw_ids, str) else raw_ids
            _check(isinstance(raw_ids, list) and raw_ids, "Choose at least one enabled eval case.")
            ids = list(dict.fromkeys(self._eval_number(raw, "Invalid eval case.") for raw in raw_ids))
            _check(all(cid in by_id and by_id[cid].get("enabled") for cid in ids), "Choose enabled eval cases.")
            raw_variants = fields.get("variants")
            _check(isinstance(raw_variants, list) and raw_variants, "Add at least one model and workflow variant.")
            s = self.settings(c)
            defaults = dict(check_timeout=s["check_timeout_s"], step_timeout=s["step_timeout_s"])
            variants = []
            for item in raw_variants:
                model = str(item.get("model") or "").strip() if isinstance(item, dict) else ""
                wf = item.get("workflow", item.get("workflow_yaml", s.get("workflow", ""))) if isinstance(item, dict) else None
                _check(valid_model(model) and isinstance(wf, str), "Each variant needs a valid model and workflow YAML.")
                workflow(wf, defaults)
                variants.append({"model": model, "workflow": wf})
            try:
                spend = float(fields.get("spend_limit_usd", fields.get("spend_limit")))
            except (TypeError, ValueError):
                raise ValueError("Enter a positive spend limit.") from None
            _check(0 < spend < float("inf"), "Enter a positive spend limit.")
            suite_id, runs = self._next_id(suites), []
            next_num = max([1_000_000_000_000] + [t["number"] for t in self.store.tickets(c=c) if t["number"] >= 1_000_000_000_000]) + 1
            share = spend / (len(ids) * len(variants))
            for cid in ids:
                case = by_id[cid]
                for vi, variant in enumerate(variants):
                    n, next_num = next_num, next_num + 1
                    runs.append(n)
                    ev = dict(suite_id=suite_id, case_id=cid, variant=vi, model=variant["model"],
                              workflow=variant["workflow"], spend_limit_usd=share, base_sha=case["base_sha"],
                              prompt=case["prompt"], expected_outcome=case.get("expected_outcome", ""),
                              check_override=case.get("check_override", ""), held_out_files=case.get("held_out_files", {}))
                    self.store.save(c, dict(number=n, title=f"Eval case {cid}", body=case["prompt"], request="",
                                            kind="eval", status="queued", run=0, started_by=login or "factory",
                                            updated_at=now(), started_at=None, eval=ev))
            suite = {"id": suite_id, "cases": ids, "variants": variants, "spend_limit_usd": spend, "runs": runs, "created_at": now()}
            self.store.put(c, "eval_suites", suites + [suite])
            return suite

    def eval_suite_results(self, suite_id):
        with self.store.lock(-6) as c:
            _, suite = self._find_by_id(c, "eval_suites", suite_id, "Eval suite not found.")
            tickets = {t.get("number"): t for t in self.store.tickets(c=c)}
            cases = {x.get("id"): x for x in self.store.get("eval_cases", [], c=c)}
            rows = []
            for n in suite.get("runs", []):
                t = tickets.get(n, {})
                ev = t.get("eval") or {}
                review = t.get("review") if isinstance(t.get("review"), dict) else None
                rows.append(dict(ev, number=n, ticket=n, status=t.get("status"), outcome_ok=bool(t.get("outcome_ok")),
                                 repo_check_passed=bool(t.get("repo_check_passed")), held_out_passed=bool(t.get("held_out_passed")),
                                 impact=t.get("impact"), review=review, changed_files=t.get("changed_files", 0),
                                 changed_lines=t.get("changed_lines", 0), cost_usd=float(t.get("cost_usd") or 0),
                                 duration_s=float(t.get("duration_s") or 0)))
            variants = []
            for vi, variant in enumerate(suite.get("variants", [])):
                mine = [x for x in rows if x["variant"] == vi]
                count, cost = len(mine), sum(x["cost_usd"] for x in mine)
                validated = sum(x["outcome_ok"] and x["repo_check_passed"] and (x["held_out_passed"] or not (
                    x.get("held_out_files") or (cases.get(x.get("case_id")) or {}).get("held_out_files"))) for x in mine)
                durs = sorted(x["duration_s"] for x in mine)
                mid = len(durs) // 2
                median = 0.0 if not durs else durs[mid] if len(durs) % 2 else (durs[mid - 1] + durs[mid]) / 2
                rate = lambda value: value / count if count else 0.0
                metrics = {"outcome_pass_rate": rate(sum(x["outcome_ok"] for x in mine)),
                           "repo_check_pass_rate": rate(sum(x["repo_check_passed"] for x in mine)),
                           "held_out_pass_rate": rate(sum(x["held_out_passed"] for x in mine)),
                           "review_approve_rate": rate(sum(
                               bool(x["review"] and x["review"].get("verdict") == "approve") for x in mine)),
                           "total_cost_usd": cost, "cost_per_pass_usd": cost / validated if validated else None,
                           "median_duration_s": median}
                variants.append({**variant, "metrics": metrics, **metrics})
            return {"suite": suite, "cases": rows, "runs": rows, "variants": variants}

    def _sync_error(self, n, exc):
        logging.getLogger(__name__).warning("Sync failed for ticket %s: %s", n, type(exc).__name__)
        try:
            with self.store.lock(n) as c:
                if t := self.store.ticket(c, n):
                    self.store.save(c, dict(t, sync_error_count=int(t.get("sync_error_count") or 0) + 1))
        except BlockingIOError:
            pass
    def sync(self):
        started = time.time()
        with self.store.lock(-1) as sync:
            settings = self.settings()
            rows = self.store.repos(sync)
            primary_row = next((r for r in rows if r["repo"].lower() == self.repo.lower()),
                               {"repo": self.repo, "agent_image": "", "labels": []})
            repos = [primary_row] + [r for r in rows if r["repo"].lower() != self.repo.lower()]
            refreshed, visible_by_repo, pulls_by_repo = set(), {}, {}

            def matching(tracker, labels):
                found = {}
                for label in labels:
                    for row in tracker.issues(label):
                        prior = found.get(row["number"], {}).get("label_id")
                        if not prior or (row.get("label_id") and row["label_id"] > prior):
                            found[row["number"]] = row
                return list(found.values())

            def refresh_all(resolved, pulls, initial, repo_name, host, tracker, external=None):
                done, visible = set(), set()
                for issue, n in resolved:
                    visible.add(n)
                    pull = pulls.get(n)
                    try:
                        self.refresh(issue, pull, settings, initial, external=external,
                                     repo=repo_name, internal_number=n, host=host, tracker=tracker)
                        if pull:
                            done.add(n)
                    except Exception as exc:
                        if repo_name.lower() != self.repo.lower():
                            logging.getLogger(__name__).warning(
                                "Sync failed for repository %s: %s", repo_name, type(exc).__name__)
                        self._sync_error(n, exc)
                return done, visible

            def sync_repo(row, primary_repo):
                repo_name = self.repo if primary_repo else row["repo"]
                repo_lower = repo_name.lower()
                if not self._repo_registered(sync, repo_name):
                    return
                host, tracker, _ = self._for_repo(repo_name)
                labels = self._repo_labels(repo_name, settings, sync)
                if primary_repo and self.ticket_source in ("linear", "jira"):
                    issues = []
                elif not tracker or not labels:
                    issues = []
                else:
                    issues = matching(tracker, labels)
                resolved = []
                for issue in issues:
                    if not self._repo_registered(sync, repo_name):
                        break
                    resolved.append((issue, self.store.resolve_ticket(self.repo, repo_name, issue["number"])))
                if not self._repo_registered(sync, repo_name):
                    return
                pulls = {}
                for p in host.pulls():
                    match = re.fullmatch(r"teeny-tiny/(\d+)-\d+", p["head"]["ref"])
                    if match:
                        n = int(match[1])
                        if n not in pulls or p["number"] > pulls[n]["number"]:
                            pulls[n] = p
                wf = host.workflow()
                with self.store.pool.connection() as mc:
                    if primary_repo:
                        self.store.put(mc, "workflow", wf)
                        if pulls:
                            self.store.put(mc, "base", next(iter(pulls.values()))["base"]["ref"])
                    else:
                        self.store.put(mc, f"workflow:{repo_lower}", wf)
                pulls_by_repo[repo_lower] = pulls
                importing = self.import_existing and not self.store.get("synced" if primary_repo else f"synced:{repo_lower}")
                done, visible = refresh_all(resolved, pulls, importing, repo_name, host, tracker)
                refreshed.update(done)
                visible_by_repo[repo_lower] = visible
                if not primary_repo:
                    with self.store.pool.connection() as mc:
                        self.store.put(mc, f"synced:{repo_lower}", started)

            for row in repos:
                primary_repo = row["repo"].lower() == self.repo.lower()
                if primary_repo:
                    sync_repo(row, True)
                else:
                    try:
                        sync_repo(row, False)
                    except Exception as exc:
                        logging.getLogger(__name__).warning(
                            "Sync failed for repository %s: %s", row["repo"], type(exc).__name__)
            # Reconcile tracked pull requests that no longer match an active issue label.
            for row in self.store.pending_reviews(sync):
                n = row["number"]
                if n in refreshed:
                    continue
                try:
                    with self.store.lock(n) as c:
                        ticket = self.store.ticket(c, n)
                        if not self._repo_registered(c, ticket.get("repo")):
                            continue
                        if not ticket.get("pr_number") or ticket["status"] not in ("pr_open", "waiting_ci", "merging"):
                            continue
                        host = self._for_repo(ticket.get("repo"))[0]
                        project_pr(ticket, host.pr(ticket["pr_number"]))
                        if ticket["status"] in ("merged", "closed"):
                            ticket.pop("approval", None)
                        self.save(c, ticket)
                except Exception as exc:
                    self._sync_error(n, exc)
            external, external_visible = self.external, set()
            if external and self.ticket_source != "github":
                src = getattr(external, "source", "external")
                try:
                    external_resolved = []
                    for issue in matching(external, settings["labels"]):
                        if not self._repo_registered(sync, self.repo):
                            break
                        external_resolved.append((issue, self.store.resolve_ticket(self.repo, self.repo, issue["number"])))
                    external_visible = {n for _, n in external_resolved}
                    done, _ = refresh_all(external_resolved, pulls_by_repo.get(self.repo.lower(), {}),
                                          not self.store.get(f"external_synced:{src}"), self.repo, self.host,
                                          self.tracker, external=external)
                    refreshed.update(done)
                except RuntimeError:
                    self.store.put(sync, f"external_delayed:{src}", True)
                else:
                    self.store.put(sync, f"external_delayed:{src}", False)
                    self.store.put(sync, f"external_synced:{src}", started)
            for ticket in (t for t in self.store.tickets(sync) if t.get("kind") != "eval"):
                n = ticket["number"]
                if ticket.get("status") not in ("queued", "running") or ticket.get("pr_number"):
                    continue
                repo_name = ticket.get("repo") or self.repo
                if not self._repo_registered(sync, ticket.get("repo")):
                    continue
                issue_no = ticket.get("issue_number", n)
                if ticket.get("external_id"):
                    tracker = self.external if self._external_match(ticket) else None
                    active, labels = external_visible, settings["labels"]
                else:
                    tracker = self._for_repo(repo_name)[1]
                    active = visible_by_repo.get(repo_name.lower(), set())
                    labels = self._repo_labels(repo_name, settings, sync)
                if not tracker or n in active or not labels:
                    continue
                try:
                    if any(row["number"] == issue_no for label in labels for row in tracker.issues(label)):
                        continue
                    with self.store.lock(n) as c:
                        current = self.store.ticket(c, n)
                        if not self._repo_registered(c, current.get("repo")):
                            continue
                        if current.get("status") not in ("queued", "running") or current.get("pr_number"):
                            continue
                        self._cancel_job(c, current)
                        self._complete_steps(current)
                        current.update(status="stopped", summary="Start label removed.", dismissed=True,
                                       ended_at=now(), updated_at=now())
                        self.save(c, current)
                except Exception as exc:
                    self._sync_error(n, exc)
            self._sync_reverts(sync)
            self.store.put(sync, "failures", 0)
            self.store.put(sync, "synced", started)

    def _sync_reverts(self, c):
        repos = [self.repo] + [r["repo"] for r in self.store.repos(c) if r["repo"].lower() != self.repo.lower()]
        for repo in repos:
            primary = repo.lower() == self.repo.lower()
            merges = {t["pr_number"]: t for t in self.store.tickets(c)
                      if (t.get("repo") or self.repo).lower() == repo.lower()
                      and t.get("merged_by") == "factory-auto" and t.get("pr_number") and t.get("head_sha")}
            if not merges:
                continue
            host = self._for_repo(repo)[0]
            reader = getattr(host, "commits", None)
            if not callable(reader):
                continue
            key = "commit_high_water" if primary else f"commit_high_water:{repo.lower()}"
            hw = self.store.get(key, c=c)
            try:
                try:
                    rows = reader(stop_sha=hw)
                except TypeError:
                    rows = reader()
            except Exception:
                continue
            rows = [dict(sha=r.get("sha") or r.get("hash") or "",
                         message=r.get("message") or ((r.get("commit") or {}).get("message")) or r.get("title") or "")
                    for r in (rows or []) if isinstance(r, dict)]
            if rows and rows[0]["sha"]:
                self.store.put(c, key, rows[0]["sha"])
            for row in rows:
                if hw and row["sha"] == hw:
                    break
                sha, msg = row["sha"], row["message"]
                hit = next((t for pr, t in merges.items() if re.search(rf"(?:#|pull/|!|\bpr\s*){pr}\b", msg, re.I)
                            or t["head_sha"][:7].casefold() in msg.casefold()), None) if sha and "revert" in msg.casefold() else None
                if not hit:
                    continue
                prev = self.settings(c)["auto_merge_level"]
                demote = prev in ("low", "low_medium")
                detail = dict(revert_sha=sha, pr_number=hit.get("pr_number"), head_sha=hit["head_sha"],
                              previous=prev, level="shadow" if demote else prev, demoted=demote)
                if not self._log(c, "circuit_breaker", f"revert:{sha}", hit.get("number"), data=detail) or not demote:
                    continue
                self.store.put(c, "settings", dict(self.store.get("settings", {}, c=c), auto_merge_level="shadow"))
                self.store.put(c, "circuit_breaker", detail)
                if self.slack:
                    n = hit["number"]
                    msg = f"Auto-merge circuit breaker tripped by revert {sha[:7]}; level changed from {prev} to shadow."
                    self._slack_update(c, n, 0, self._slack_header(hit, n, "circuit_breaker", run=0, summary=msg),
                                       urgent=True, coalesce=0)

    def _owns_head_checks(self, t, pr, allowed):
        return (str(t.get("started_by") or "").lower() in allowed and t.get("run", 0) > 0
                and bool(re.fullmatch(rf"teeny-tiny/{t['number']}-\d+", pr["head"]["ref"])))

    def _owns_head(self, t, pr, allowed, host=None, tracker=None):
        host, tracker = host or self.host, tracker or self.tracker
        if t.get("pr_number") != pr["number"]: return False
        if t.get("published_sha") == pr["head"]["sha"]: return True
        if not self._owns_head_checks(t, pr, allowed): return False
        published, base_sha = t.get("published_sha") or "", (pr.get("base") or {}).get("sha") or ""
        reader = getattr(host, "commits", None)
        if not published or not base_sha or not callable(reader): return False
        try: rows = reader(pr["head"]["ref"])
        except Exception: return False
        head = next((row for row in rows or [] if isinstance(row, dict) and row.get("sha") == pr["head"]["sha"]), None)
        if not head: return False
        parents = [p.get("sha") if isinstance(p, dict) else p for p in head.get("parents") or []]
        if len(parents) != 2 or set(parents) != {published, base_sha}: return False
        bot = str(getattr(tracker, "login", "") or "").casefold()
        bot_mail = str(getattr(host, "author_email", "") or "").casefold()
        dict_of = lambda obj, k: obj[k] if isinstance(obj, dict) and isinstance(obj.get(k), dict) else {}
        def trusted(role):
            user, meta = dict_of(head, role), dict_of(dict_of(head, "commit"), role)
            login = str(user.get("login") or "").casefold()
            if login:
                return login in allowed or login == bot or user.get("type") == "Bot" or login == "web-flow"
            name, mail = str(meta.get("name") or "").casefold(), str(meta.get("email") or "").casefold()
            return bool(name or mail) and (name in allowed or name == bot or name == "github"
                                           or (bot_mail and mail == bot_mail) or mail == "noreply@github.com")
        return trusted("author") and trusted("committer")

    def refresh(self, issue, pull, settings, importing, external=None, repo=None, internal_number=None, host=None, tracker=None):
        repo_name = repo or self.repo
        n = internal_number if internal_number is not None else issue["number"]
        host, tracker = host or self.host, tracker or self.tracker
        with self.store.lock(n) as c:
            if not self._repo_registered(c, repo_name):
                return
            t = self.store.ticket(c, n)
            first = not t
            external_id, external_source = issue.get("external_id"), issue.get("external_source")
            if t and (t.get("external_id") != external_id or t.get("external_source") != external_source):
                raise ValueError("Ticket identity mismatch.")
            if pull and pull.get("state") != "open" and (not t or t.get("pr_number") != pull["number"]):
                pull = None
            t.update(self._issue_ticket(issue, repo_name, n))
            issue_no = t.get("issue_number", n)
            actor = issue.get("label_actor", "")
            allowed = self.allowed & {p["github"].lower() for p in settings["people"]}
            if first:
                t.update(started_by=actor, run=0, updated_at=epoch(issue["updated_at"]),
                         status="no_pr", summary="Waiting for an authorized label.")
                set_starter(t, issue.get("label_actor_id"))
            if t["status"] in ACTIVE:
                return
            prior_status, prior_merged_by = t.get("status"), t.get("merged_by", "")
            ext = self._require_external(t, external) if external_id else None
            comments = ext.comments(external_id) if external_id else (tracker.comments(issue_no) if issue.get("comments") else [])
            reviews, inline = [], []
            if pull:
                pr = host.pr(pull["number"]) if pull["state"] == "open" else pull
                # pulls() only returns this app's branches in the configured repository.
                imported = not t.get("run") and issue.get("label_id") and actor.lower() in allowed
                exact_head = t.get("pr_number") == pr["number"] and t.get("published_sha") == pr["head"]["sha"]
                own_head = self._owns_head(t, pr, allowed, host=host, tracker=tracker)
                owned = not t.get("dismissed") and (imported or (own_head and t["started_by"].lower() in allowed))
                recovered = (t.get("status") == "failed" and t.get("unconfirmed") and owned and exact_head and pr["state"] == "open")
                if recovered:
                    t.pop("unconfirmed", None)
                    t.pop("errors", None)
                    t.update(failure="", ended_at=t.get("ended_at") or now())
                    self._complete_steps(t, True)
                    project_pr(t, pr)
                if not recovered and not (t.get("status") in ("question", "failed", "stopped") and pr["state"] == "open" and (t.get("head_sha") == pr["head"]["sha"] or t.get("unconfirmed"))):
                    project_pr(t, pr)
                if owned and t.get("ci") in ("passed", "failed") and t.get("head_sha"):
                    first_sha = t.get("first_published_sha") or t.get("published_sha") or t["head_sha"]
                    repaired = t.get("run", 0) > 1 or t["head_sha"] != first_sha or any(
                        e["kind"] == "auto_repair" and e["ticket"] == n
                        and (e.get("data") or {}).get("pr_number") == t.get("pr_number") for e in self.store.decisions())
                    self._log(c, "ci_result", f"ci_result:{n}:{t.get('run', 0)}:{t['head_sha']}", n,
                              data=dict(run=t.get("run", 0), pr_number=t.get("pr_number"), head_sha=t["head_sha"],
                                        status=t["ci"], passed=t["ci"] == "passed", first_try=not repaired))
                if external_id or tracker is host:
                    replies = host.comments(pull["number"])
                    if external_id:
                        replies = [dict(r, id=epoch(r["created_at"]) * 1000000) for r in replies]
                    comments += replies
                if owned and pr.get("state") == "open":
                    reviews = [normalize_review(r) for r in getattr(host, "reviews", lambda n: [])(pull["number"])]
                    inline = [normalize_review_comment(r) for r in getattr(host, "review_comments", lambda n: [])(pull["number"])]
            if approval := t.pop("approval", None):
                if not pull:
                    t.update(status="failed", failure="The approved pull request is missing.")
                elif (t["head_sha"] == approval["sha"] and t["pr_number"] == approval["pr"] and approval.get("base") and t.get("base_branch") == approval.get("base") and now() - approval["at"] < 86400 and not t["conflict"]):
                    if t["ci"] == "passed" and view(t)["can_merge"]:
                        if not self._repo_registered(c, repo_name):
                            return
                        try:
                            host.merge(t["pr_number"], t["head_sha"], base=approval["base"])
                        except (ValueError, RuntimeError) as exc:
                            self.fail(c, t, f"Merge refused: {exc}")
                        else:
                            t.update(status="merged", merged_by=approval["actor"])
                    elif t["status"] == "waiting_ci":
                        t.update(status="merging", approval=approval)
            comments.sort(key=lambda x: x["id"])
            bot = ext.login if external_id else tracker.login
            if prior_merged_by == "factory-auto" and t.get("status") == "merged": t["merged_by"] = "factory-auto"
            for r in reviews:
                u, login = r.get("user") or {}, (r.get("user") or {}).get("login", "")
                if login and u.get("type") != "Bot" and login.casefold() != str(bot).casefold():
                    self._log(c, "review", f"decision:review:github:{pr['number']}:{r.get('id') or login + r.get('created_at', '')}", n, "github", login, dict(state=r.get("state", ""), pr_number=pr["number"], head_sha=pr["head"]["sha"]))
                    if r.get("state") == "CHANGES_REQUESTED":
                        self._log(c, "review_revision", f"review_revision:{n}:{pr['number']}:{r.get('id') or login + r.get('created_at', '')}", n, "github", login,
                                  dict(pr_number=pr["number"], review_id=r.get("id") or 0, head_sha=pr["head"]["sha"]))
            if pull and prior_status in ("pr_open", "waiting_ci") and pr.get("state") != "open" and t.get("merged_by") != "factory-auto":
                kind = "merge" if t.get("status") == "merged" else "close"
                actor = ((pr.get("merged_by") if kind == "merge" else pr.get("closed_by")) or {}).get("login", "")
                self._log(c, kind, f"decision:{kind}:github:{n}:{pr['number']}:{pr['head']['sha']}", n, "github", actor, dict(pr_number=pr["number"], head_sha=pr["head"]["sha"], base=(pr.get("base") or {}).get("ref", "")))
            t["messages"] = thread_messages(issue, comments, bot, reviews, inline)
            previous = restore(comments, bot)
            if first and not pull:
                if previous:
                    t.update(previous)
                elif importing:
                    t.update(status="stopped", summary="Imported existing ticket. Retry to start work.")
                elif actor.lower() in allowed and issue.get("label_id"):
                    self.queue(c, t, actor, github_id=issue.get("label_actor_id"))
            for comment in reversed(comments):
                user = comment["user"]["login"]
                text = comment.get("body") or ""
                if comment["id"] <= t.get("last_comment", 0):
                    break
                if user == bot:
                    continue
                if (user.lower() in allowed and comment["user"].get("type") == "User"
                        and re.match(r"^@" + re.escape(bot.removesuffix("[bot]")) + r"\b", text.strip(), re.I)
                        and view(t)["can_message"] and not first):
                    if t.get("status") == "question": self._log(c, "answer", f"decision:answer:github:{n}:{comment['id']}", n, "github", user, {"text": text[:500]})
                    self.queue(c, t, user, text, github_id=comment["user"].get("id"))
                    break
            if (t.get("status") == "stopped" and t.get("dismissed") and t.get("summary") == "Start label removed." and actor.lower() in allowed):
                self.queue(c, t, actor)
            if pull and owned and pr.get("state") == "open" and not first and view(t)["can_message"]:
                self._queue_review(c, t, reviews, inline, allowed, bot)
            if pull and owned and t["status"] == "pr_open" and not self.store.get("paused", c=c):
                kind = "conflict" if t["conflict"] else "ci" if t["ci"] == "failed" else ""
                enabled = settings["repair_conflicts"] if kind == "conflict" else settings["repair_ci"]
                if kind and enabled:
                    base_sha = (pr.get("base") or {}).get("sha", "")
                    state = ([t["pr_number"], t["head_sha"], base_sha] if kind == "conflict" else [t["pr_number"], t["head_sha"]])
                    repairs = t.get("auto_repairs") or []
                    spent = t.get("total_cost_usd") if t.get("total_cost_usd") is not None else t.get("cost_usd")
                    if (state not in repairs and len(repairs) < 5 and float(spent or 0) < settings["spend_limit_usd"]):
                        t["auto_repairs"] = repairs + [state]
                        request = ("Resolve the conflict and keep both sides' changes." if kind == "conflict" else
                                   "Reproduce the failing checks locally and fix the cause. Do not weaken checks. " + t["ci_url"]
                                   + " Failed checks: " + ", ".join(pr.get("failed_checks", []))[:400])
                        self.queue(c, t, actor if imported else t["started_by"], request, kind, github_id=issue.get("label_actor_id") if imported else t.get("started_by_id"))
                        self._log(c, "auto_repair",
                                  f"auto_repair:{n}:{t.get('run', 0) + 1}:{kind}:{t.get('pr_number')}:{t.get('head_sha')}:{base_sha}",
                                  n, data=dict(run=t.get("run", 0) + 1, kind=kind, pr_number=t.get("pr_number"),
                                               head_sha=t.get("head_sha"), base=base_sha, base_ref=(pr.get("base") or {}).get("ref", "")))
            if pull and owned and pr.get("state") == "open" and not self.store.get("paused", c=c):
                if not self._repo_registered(c, repo_name):
                    return
                self._auto_merge(c, t, pr, settings, reviews, host=host, tracker=tracker)
            if not self._repo_registered(c, repo_name):
                return
            t["last_comment"] = max([t.get("last_comment", 0)] + [r["id"] for r in comments + reviews + inline])
            self.save(c, t)

    def _eligible(self, t, level, reviews, tracker=None):
        if level == "off": return False
        allowed, review = (("low", "medium") if level == "low_medium" else ("low",)), t.get("review")
        if t.get("impact") not in allowed or t.get("ci") != "passed" or not view(t)["can_merge"]: return False
        if not any(isinstance(x, str) and "passed" in x.casefold() and not x.startswith("model-reported") for x in t.get("tested") or []): return False
        if (review or any(isinstance(s, dict) and s.get("review") for s in t.get("steps") or [])) and (not isinstance(review, dict) or review.get("verdict") != "approve"): return False
        bot, latest = str(getattr(tracker or self.tracker, "login", "")).casefold(), {}
        for r in sorted(reviews or [], key=lambda x: x.get("id") or 0):
            u, state = r.get("user") or {}, r.get("state", "")
            login = str(u.get("login") or "").casefold()
            if login and login != bot and u.get("type") != "Bot" and state in ("CHANGES_REQUESTED", "APPROVED", "DISMISSED"): latest[login] = state
        return "CHANGES_REQUESTED" not in latest.values()

    def _auto_merge(self, c, t, pr, settings, reviews, host=None, tracker=None):
        host, tracker = host or self.host, tracker or self.tracker
        level = settings.get("auto_merge_level", "off")
        behind = bool(t.get("behind"))
        eligible = dict(t, mergeable=True) if behind and not t.get("mergeable") else t
        if not self._eligible(eligible, level, reviews, tracker=tracker): return
        n, number, sha = t["number"], pr["number"], pr["head"]["sha"]
        base = (pr.get("base") or {}).get("ref") or t.get("base_branch") or ""
        base_sha = (pr.get("base") or {}).get("sha") or ""
        data = dict(pr_number=number, head_sha=sha, base=base, impact=t.get("impact"))
        if level == "shadow":
            self._log(c, "shadow", f"shadow:{number}:{sha}", n, data=dict(data, would_auto_merge=True))
            return
        if behind:
            key = [number, sha, base_sha]
            updates = t.get("branch_updates") or []
            if key in updates: return
            t["branch_updates"] = updates + [key]
            try: host.update_branch(number, sha)
            except (ValueError, RuntimeError): return
            return
        try: host.merge(number, sha, base=base)
        except (ValueError, RuntimeError): return
        t.update(status="merged", merged_by="factory-auto", ended_at=now(), updated_at=now())
        self._log(c, "auto_merge", f"auto_merge:{number}:{sha}", n, actor="factory-auto", data=dict(data, merged_by="factory-auto"))

    def _queue_review(self, c, t, reviews, inline, allowed, bot):
        checkpoint = t.get("last_comment", 0)
        def fresh(row):
            login = (row.get("user") or {}).get("login", "").casefold()
            return (row["id"] > checkpoint and login in allowed and login != bot.casefold() and (row.get("user") or {}).get("type") == "User")
        mention = re.compile(r"^@" + re.escape(bot.removesuffix("[bot]")) + r"\b", re.I)
        review = next((r for r in reviews if fresh(r) and r["state"] == "CHANGES_REQUESTED"), None)
        hit = next((r for r in inline if fresh(r) and mention.match((r.get("body") or "").strip())), None)
        if not review and not hit:
            return
        actor = ((review or hit).get("user") or {}).get("login") or ""
        review = review or next((r for r in reviews if r["id"] == hit.get("review_id")), None)
        group = [r for r in inline if review and r.get("review_id") == review.get("id") and (r.get("user") or {}).get("type") != "Bot"]
        if hit and hit not in group:
            group.append(hit)
        lines = [f"Review ({review.get('state')}):\n{review.get('body') or ''}".strip()] if review else []
        lines += [review_comment_text(r) for r in group]
        self.queue(c, t, actor, "\n\n".join(filter(None, lines)) or "Review requested changes.", "message")

    def tick(self):
        for n in self.store.active():
            pending = None
            try:
                with self.store.lock(n) as c:
                    t = self.store.ticket(c, n)
                    if t.get("status") not in ACTIVE:
                        continue
                    pickup = t.get("pickup_run", 0)
                    try:
                        self.advance(c, t)
                        t.pop("errors", None)
                    except Exception as exc:
                        t["errors"] = t.get("errors", 0) + 1
                        if isinstance(exc, RuntimeError) and t["errors"] < 5:
                            pass
                        elif isinstance(exc, RuntimeError):
                            self.fail(c, t, "Agent service unavailable.")
                        else:
                            self.fail(c, t, str(exc) or "Agent service failed.")
                    self.save(c, t)
                    if t.get("status") == "running" and t.get("pickup_run", 0) != pickup:
                        pending = (t, t.get("pickup_run", 0))
                if pending:
                    self._pickup(*pending)
            except Exception:
                continue

    def keep_resume(self, t, job):
        checkpoint, meta = (job or {}).get("checkpoint"), (job or {}).get("meta")
        if isinstance(checkpoint, dict) and isinstance(meta, dict) and (checkpoint.get("index") or 0) > 0:
            t["resume"] = dict(branch=meta.get("branch"), head=meta.get("head"),
                               default_sha=meta.get("default_sha"), checkpoint=checkpoint)

    def fail(self, c, t, reason):
        job = self.store.job(c, t["number"])
        self.store.cancel(c, t["number"])
        self._complete_steps(t)
        if t.get("kind") == "eval":
            self._eval_fields(t, {}, "failed", job["spent"] if job else t.get("cost_usd"))
            t["failure"] = reason
        else:
            self.keep_resume(t, job)
            t.update(status="failed", failure=reason, ended_at=now(), updated_at=now())
        if job:
            self._record_run(t, job, "failed")

    def _record_run(self, t, job, status):
        t["total_cost_usd"] = float(t.get("total_cost_usd") or 0) + float(job["spent"] or 0)
        verdict = r.get("verdict") if isinstance(r := t.get("review"), dict) else None
        t["run_history"] = [*(t.get("run_history") or []), dict(
            run=t.get("run", 0), status=status, cost_usd=job["spent"], impact=t.get("impact"),
            verdict=verdict, started_at=t.get("started_at"), ended_at=t.get("ended_at"))]

    def advance(self, c, t):
        n = t["number"]
        if not self._repo_registered(c, t.get("repo")):
            self._stop_removed(c, t)
            return
        if t.get("external_id"):
            self._require_external(t)
        if t["status"] == "queued":
            if self.store.get("paused", c=c): return
            self.store.model_lock(c)
            s = self.settings(c)
            ev = t.get("eval") if t.get("kind") == "eval" else None
            repo = t.get("repo") or self.repo
            primary = repo.lower() == self.repo.lower()
            if primary:
                _check(ev or "workflow_error" not in s, s.get("workflow_error", ""))
                plan = workflow(ev.get("workflow", s.get("workflow", "")) if ev else s.get("workflow", ""),
                                dict(check_timeout=s["check_timeout_s"], step_timeout=s["step_timeout_s"]))
                if ev: plan["check"] = ev.get("check_override") or plan["check"]
                else: plan["steps"][:-1] = s["workflow_steps"]
            else:
                wf_text = self.store.get(f"workflow:{repo.lower()}", c=c)
                if wf_text is None:
                    return
                plan = workflow(wf_text, dict(check_timeout=s["check_timeout_s"], step_timeout=s["step_timeout_s"]))
                if ev: plan["check"] = ev.get("check_override") or plan["check"]
            plan["steps"] = select_steps(plan["steps"], t.get("labels")) if not ev or t.get("labels") else plan["steps"]
            default_model, spend = (ev["model"], ev["spend_limit_usd"]) if ev else (s["default_model"], s["spend_limit_usd"])
            models = [step.get("model") or default_model for step in plan["steps"][:-1]]
            if not self.store.claim(c, n, s["max_concurrent"], now()): return
            t.update(status="running", cost_usd=None, started_at=now(), run=t.get("run", 0) + 1, updated_at=now(),
                     steps=plan["steps"], models=list(dict.fromkeys(models)))
            if t.get("kind") != "eval": t["pickup_run"] = t["run"]
            t.setdefault("branch", f"teeny-tiny/{n}-{time.time_ns() // 1000}")
            extra = {k: t[k] for k in ("prior_question", "prior_summary", "recent_messages", "prior_impact") if t.get(key := k)}
            cfg = self.store.repo_config(repo, c) if not primary else None
            worker_image = cfg["agent_image"] if cfg and cfg.get("agent_image") else self.cluster.image
            t["task"] = {**plan, "worker_image": worker_image, "default_model": default_model, "spend_limit_usd": spend,
                         "auto_ci": s["auto_ci"], "issue_number": t.get("issue_number", n),
                         **{k: t[k] for k in ("number", "title", "body", "kind", "request")},
                         **({"held_out_files": ev.get("held_out_files") or {}, "eval": True} if ev else {}), **extra}
            if not primary:
                t["task"]["repo"] = repo
            return
        job = self.store.job(c, n)
        if not job: return self.fail(c, t, "The job record is missing.")
        deadline = job["deadline"]
        if deadline is None:
            task = job["task"] or t.get("task") or {}
            starts = [v for v in (t.get("started_at"), job["touched"]) if v is not None]
            deadline = (min(starts) if starts else now()) + (task.get("timeout") or 0)
        job["deadline"] = deadline
        if now() >= deadline:
            self.cluster.delete(job["id"], job["attempt"])
            return self.fail(c, t, "The agent reached its time or idle limit.")
        totals = {"0": 0, **(job["task"] or {}).get("step_totals", {})}
        for i, step in enumerate(t["steps"]):
            step["cost_usd"] = max(0, totals[str(i + 1)] - totals[str(i)]) if str(i) in totals and str(i + 1) in totals else 0
        extra = sorted((int(k.split(":")[0]), int(k.split(":")[1]), v)
                       for k, v in totals.items() if isinstance(k, str) and re.fullmatch(r"\d+:\d+", k))
        prev = totals.get(str(len(t["steps"])), 0)
        for _, step_i, spent in extra:
            if 0 <= step_i < len(t["steps"]):
                step = t["steps"][step_i]
                step["cost_usd"] = max(0, (step.get("cost_usd") or 0) + spent - prev)
            prev = spent
        if job["result"]:
            self.finish(c, t, job)
            return
        if not job["prepared"]:
            ev = t.get("eval") if t.get("kind") == "eval" else None
            publisher = self._for_repo(t.get("repo"))[2]
            if ev:
                source, meta = publisher.prepare(n, t["branch"], "", False, deadline=deadline, pinned_base=ev["base_sha"], exclude=(ev.get("held_out_files") or {}).keys())
            else:
                source, meta = publisher.prepare(n, t["branch"], t.get("head_sha", ""), t["kind"] == "conflict", deadline=deadline)
            meta["repair_ci"] = t["kind"] == "ci"
            task = t.pop("task")
            resume = t.pop("resume", None)
            if (isinstance(resume, dict) and isinstance(resume.get("checkpoint"), dict)
                    and (resume.get("branch"), resume.get("head"), resume.get("default_sha"))
                    == (meta.get("branch"), meta.get("head"), meta.get("default_sha"))):
                task["checkpoint"] = resume["checkpoint"]
            task["conflict_files"] = meta["conflict_files"]
            self.store.prepare(c, n, source, meta, task, deadline)
            return
        t["cost_usd"] = job["spent"]
        contacted = job["contacted"]
        if contacted and now() - max(job["touched"], contacted) > 1800:
            self.cluster.delete(job["id"], job["attempt"])
            return self.fail(c, t, "The agent reached its time or idle limit.")
        checkpoint = job["checkpoint"] if isinstance(job["checkpoint"], dict) else {}
        active = checkpoint.get("active")
        index = active if type(active) is int and 0 <= active <= len(t["steps"]) else job["progress"] or 0
        for i, step in enumerate(t["steps"]):
            step["state"] = "done" if i < index else "live" if i == index and contacted else "pending"
        attempt = job["attempt"]
        status = self.cluster.status(job["id"], attempt) if attempt else "missing"
        if status == "running":
            if not contacted or now() - (job["heartbeat"] or contacted) <= 180: return
            self.cluster.delete(job["id"], attempt)
        if status == "missing" and attempt:
            return self.cluster.start(job["id"], attempt, job["deadline"], job["task"]["worker_image"])
        if attempt >= 4:
            return self.fail(c, t, "Agent stopped after three replacements.")
        self.store.attempt(c, n, self.cluster.digest(job["id"], attempt + 1), now())

    def proof(self, result):
        impact = result.get("impact")
        review = result.get("review") if isinstance(result.get("review"), dict) else None
        if not impact and not review: return ""
        one = lambda value, limit: " ".join(safe(str(value)).split())[:limit]
        checks = result.get("checks")
        if not isinstance(checks, list) or not checks:
            tested = result.get("tested")
            checks = [x for x in tested if str(x).startswith("ran `")] if isinstance(tested, list) else []
        lines = ["## Proof of work", f"- Impact: **{one(impact or 'unknown', 20)}**", "- Executed checks: " + ("; ".join(one(x, 200) for x in checks[:8]) if checks else "none")]
        if review:
            findings = review.get("findings")
            findings = [one(x, 300) for x in findings[:8]] if isinstance(findings, list) else []
            lines.append(f"- Reviewer: **{one(review.get('verdict', ''), 40)}**" + (f" ({one(review['model'], 160)})" if review.get("model") else "") + (" — " + "; ".join(findings) if findings else ""))
        return "\n".join(lines)

    def finish(self, c, t, job):
        if not self._repo_registered(c, t.get("repo")):
            self._stop_removed(c, t)
            return
        result, n, status = job["result"], t["number"], job["result"]["status"]
        host, tracker, publisher = self._for_repo(t.get("repo"))
        issue_no = t.get("issue_number", n)
        summary = safe(result.get("summary", ""))[:30000]
        t.update(summary=summary, cost_usd=job["spent"], tested=result.get("tested", []), ended_at=now(), updated_at=now(),
                 **{key: result[key] for key in ("impact", "impact_reasons", "review") if key in result})
        if status == "pr" and t.get("prior_impact"):
            t["impact"] = max(t.get("impact") or "low", t["prior_impact"], key=("low", "medium", "high").index)
        text = safe(result.get("question") or summary)[:30000]
        if t.get("kind") == "eval":
            self._eval_fields(t, result, status, job["spent"])
            if status in ("failed", "question"): t["failure" if status == "failed" else "question"] = text
            self._complete_steps(t, True)
        elif status == "pr":
            followup = bool(t.get("pr_number"))
            closing = f"Fixes {t['identifier']}\n{t['ticket_url']}" if t.get("external_id") else f"Closes #{issue_no}"
            proof = self.proof(result)
            body = f"{summary}\n\n{closing}" + (f"\n\n{proof}" if proof else "")
            try:
                pr = publisher.publish(n, t["branch"], job["meta"], result["files"], safe(job["task"]["title"])[:180],
                                       body, job["task"]["auto_ci"], job["deadline"])
            except ValueError as exc:
                if getattr(exc, "sha", None):
                    t.update(head_sha=exc.sha, published_sha=exc.sha, pr_number=exc.number, unconfirmed=True)
                raise
            project_pr(t, pr)
            t["published_sha"] = t["head_sha"]
            t["first_published_sha"] = t.get("first_published_sha") or t["head_sha"]
            if followup and callable(getattr(host, "comment", None)):
                host.comment(pr["number"], f"Updated in {t['head_sha']}.\n\n{summary}".strip(), f"<!-- tf:update:{t['head_sha']} -->")
            self._complete_steps(t, True)
        else:
            if status == "failed" and job["task"].get("budget_blocked"):
                text = "Spending limit reached. The next model request exceeds the remaining budget."
            marker = f"<!-- tf:run:{job['id']}:{status} -->"
            self._post_comment(t, issue_no, marker + "\n" + text, marker, tracker=tracker)
            t.update(status=status, question=text if status == "question" else "", failure=text if status == "failed" else "")
        self.keep_resume(t, job) if status == "failed" else t.pop("resume", None)
        review = result.get("review") if isinstance(result.get("review"), dict) else None
        if t.get("kind") != "eval" and review and review.get("lessons"):
            self._append_lessons(review.get("lessons"), t.get("number"), "review", repo=t.get("repo") or self.repo)
        if status == "pr" and t.get("kind") != "eval" and review and review.get("verdict") in ("approve", "revise"):
            kind = "review_revision" if review["verdict"] == "revise" else "review"
            self._log(c, kind, f"{kind}:internal:{n}:{job['id']}", n, data=dict(pr_number=t.get("pr_number"), review_id=job["id"]))
        self._record_run(t, job, status)
        event_data = dict(status=status, outcome=status, impact=t.get("impact"),
                          verdict=review.get("verdict") if review else None, spend=job["spent"], would_auto_merge=None)
        self._log(c, status, f"run:{job['id']}:{status}", n, actor=t.get("started_by", ""), data=event_data)
        self.store.cancel(c, n)
