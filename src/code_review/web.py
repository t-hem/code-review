"""The web page: reviews, their rounds and findings, and incidents. It has no login, like the other apps here, so it is
for the tailnet only."""

import asyncio
import json
import time
from html import escape
from urllib.parse import parse_qs, urlsplit

from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse
from starlette.routing import Route

from .report import sort_of
from .service import Service
from .store import label

STYLE = """
:root { color-scheme: light dark; --line: light-dark(#d8dade, #34383f); --dim: light-dark(#5c636e, #9aa1ac); }
body { font: 15px/1.5 system-ui, sans-serif; max-width: 62rem; margin: 0 auto; padding: 1.5rem 1rem 4rem; }
h1 { font-size: 1.3rem; } h2 { font-size: 1.05rem; margin-top: 2rem; }
a { color: light-dark(#0b57c2, #7db4ff); }
.scroll { overflow-x: auto; } table { border-collapse: collapse; width: 100%; }
th, td { text-align: left; vertical-align: top; padding: .45rem .8rem .45rem 0; border-bottom: 1px solid var(--line); }
th, .dim { color: var(--dim); font-weight: normal; }
.finding { border: 1px solid var(--line); border-radius: 6px; padding: .2rem 1rem .8rem; margin: .8rem 0; }
.finding p { white-space: pre-wrap; overflow-wrap: anywhere; margin: .5rem 0; }
.bad { color: light-dark(#b3261e, #ff8a80); } .good { color: light-dark(#1b7a3d, #6fd58f); }
.start { display: grid; gap: .6rem; max-width: 34rem; } .start label { display: grid; gap: .2rem; }
input, select, textarea { font: inherit; padding: .3rem; box-sizing: border-box; width: 100%; }
.start button { justify-self: start; }
button { font: inherit; padding: .25rem .8rem; } form { display: inline; }
"""
WORDS = {
    "reviewing": "Under review",
    "clear": "Clear",
    "changes_requested": "Changes requested",
    "superseded": "Replaced by a newer commit",
    "failed": "Could not be completed",
}
FULL_WORDS = WORDS | {"clear": "Nothing serious found", "changes_requested": "Serious findings"}
TONES = {"clear": "good", "merged": "good", "changes_requested": "bad", "failed": "bad"}


def when(at: float) -> str:
    return time.strftime("%b %-d, %H:%M", time.localtime(at))


def tone(state: str, words: str) -> str:
    return f'<span class="{TONES.get(state, "")}">{escape(words)}</span>'


def page(title: str, body: str, status: int = 200) -> HTMLResponse:
    head = (
        '<!doctype html><html lang="en"><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        f"<title>{escape(title)}</title><style>{STYLE}</style>"
    )
    # Reviews quote other people's code, so nothing in them may ever run.
    policy = "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; frame-ancestors 'none'"
    return HTMLResponse(f"{head}<body>{body}</body></html>", status, {"Content-Security-Policy": policy})


def table(heads: list[str], rows: list[list[str]], empty: str) -> str:
    if not rows:
        return f'<p class="dim">{empty}</p>'
    top = "".join(f"<th>{h}</th>" for h in heads)
    body = "".join("<tr>" + "".join(f"<td>{cell}</td>" for cell in row) + "</tr>" for row in rows)
    return f'<div class="scroll"><table><tr>{top}</tr>{body}</table></div>'


def button(action: str, words: str) -> str:
    return f'<form method="post" action="{action}"><button>{words}</button></form>'


def subject(review) -> str:
    return f"{review['repo']} " + (f"#{review['pr']}" if review["pr"] else f"{review['branch']}, full review")


def build(service: Service) -> Starlette:
    def query(sql: str, *args):
        return service.store.db.execute(sql, args).fetchall()

    def home(request: Request) -> HTMLResponse:
        incidents = [
            [
                str(r["id"]),
                escape(r["repo"]),
                when(r["at"]),
                f"<code>{r['old'][:7]}</code> to <code>{r['new'][:7]}</code>",
            ]
            + [button(f"/incidents/{r['id']}/accept", "Accept")]
            for r in query("SELECT * FROM incidents WHERE state='open' ORDER BY id DESC")
        ]
        reviews = []
        for r in query("SELECT * FROM reviews ORDER BY id DESC LIMIT 100"):
            last = service.store.current_round(r["id"])
            if r["pr"] is None and last is None:  # it only has findings that a pull request left for later
                state = "Not reviewed yet"
            elif r["pr"] is None:
                state = tone(last["state"], FULL_WORDS[last["state"]])
            elif r["state"] != "open":
                state = tone(r["state"], r["state"].capitalize())
            elif service.paused(r["id"]):
                state = tone("failed", "Paused after too many rounds")
            else:
                state = tone(last["state"], WORDS[last["state"]]) if last else "Waiting"
            if r["origin"] != "ours":
                state += " (someone else's PR)"
            name = f'<a href="/reviews/{r["id"]}">{escape(subject(r))}</a>'
            reviews.append(
                [
                    name,
                    state,
                    str(last["number"]) if last else "",
                    when(last["created"] if last else r["created"]),
                ]
            )
        projects = [
            [escape(p.repo), "On" if p.merge else "Paused", escape(p.model)] for p in service.config.projects
        ]
        body = "<h1>Code Review</h1>"
        if incidents:
            body += "<h2>Changes that skipped review</h2>" + table(
                ["", "Repository", "When", "Commits", ""], incidents, ""
            )
        options = "".join(f"<option>{escape(p.repo)}</option>" for p in service.config.projects)
        start = (
            f'<form class="start" method="post" action="/full"><label>Project<select name="repo">{options}</select></label>'
            '<label>Branch<input name="branch" placeholder="The default branch"></label>'
            '<label>Look at this in particular (optional)<textarea name="focus" rows="3" maxlength="4000"></textarea></label>'
            "<button>Start full review</button></form>"
        )
        body += "<h2>Reviews</h2>" + table(
            ["Review", "State", "Round", "Last activity"], reviews, "No reviews yet."
        )
        accepted = [
            [
                escape(p.repo),
                f'{r["id"]}: {escape(r["title"])}<p class="dim">{r["severity"]}, {escape(r["location"])}</p>',
                f'{escape(r["reason"])}<p class="dim">{escape(r["agent"])}, {when(r["at"])}</p>',
                button(f"/risks/{r['finding']}/reopen", "Reopen"),
            ]
            for p in service.config.projects
            for r in service.store.accepted(p.repo)
        ]
        if accepted:
            body += "<h2>Accepted risks</h2>" + table(["Repository", "Finding", "Reason", ""], accepted, "")
        body += "<h2>Review a whole repository</h2>" + start
        body += "<h2>Forgotten work</h2>" + forgotten()
        body += "<h2>Projects</h2>" + table(["Repository", "Merging", "Reviewer"], projects, "No projects.")
        return page("Code Review", body)

    def forgotten() -> str:
        rows, body = [], ""
        for r in query("SELECT * FROM checkups WHERE id IN (SELECT max(id) FROM checkups GROUP BY repo)"):
            result = json.loads(r["result"])
            notes = [f"{host} {why}" for host, why in result["missing"].items()]
            notes += [result["setting"]] if result["setting"] else []
            body += (
                f'<p class="dim">{escape(r["repo"])}, checked {when(r["at"])}. {escape(". ".join(notes))}</p>'
            )
            for i in result["items"]:
                since = when(i["at"]) if i["at"] else "Unknown"
                what = f"{i['what']} {i['name']}"
                rows.append([escape(r["repo"]), escape(i["where"]), escape(what), since, escape(i["risk"])])
        heads = ["Repository", "Where", "What", "Last active", "At risk"]
        body += table(heads, rows, "Nothing found.") if body else '<p class="dim">Not checked yet.</p>'
        body += button("/checkup", "Check now") if not service.checkup_wanted else "<p>Checking…</p>"
        kept = [
            [escape(r["repo"]), escape(r["branch"]), f"<code>{r['sha'][:7]}</code>", when(r["at"])]
            + [button(f"/retained/{r['id']}/stop", "Stop keeping")]
            for r in query("SELECT * FROM retained ORDER BY repo, branch")
        ]
        if kept:
            body += "<h2>Branches to keep</h2>" + table(
                ["Repository", "Branch", "From", "Since", ""], kept, ""
            )
        return body

    def review(request: Request) -> HTMLResponse:
        number = request.path_params["id"]
        found = query("SELECT * FROM reviews WHERE id=?", number)
        if not found:
            return page("Not found", '<p>There is no such review. <a href="/">All reviews</a></p>', 404)
        r, last = found[0], service.store.current_round(number)
        title, words = subject(r), WORDS if r["pr"] else FULL_WORDS
        body = f'<p><a href="/">All reviews</a></p><h1>{escape(title)}</h1>'
        if r["pr"]:
            link = f"https://github.com/{escape(r['repo'])}/pull/{r['pr']}"
            body += f'<p><a href="{link}">Pull request on GitHub</a></p>'
        if last and last["state"] == "failed" and r["state"] == "open":
            body += "<p>No reviewer finished this round, so the PR is blocked.</p>" + button(
                f"/reviews/{number}/retry", "Try again"
            )
        if r["state"] == "open" and service.paused(number):
            body += "<p>Too many rounds without passing, so new pushes aren't reviewed.</p>"
            body += button(f"/reviews/{number}/continue", "Allow more rounds")
        rounds = [
            [
                str(x["number"]),
                f"<code>{x['sha'][:7]}</code>",
                tone(x["state"], words[x["state"]]),
                when(x["created"]),
            ]
            + [
                (f'<p class="dim">Asked to look at: {escape(x["focus"])}</p>' if x["focus"] else "")
                + escape(x["summary"] or "")
            ]
            for x in query("SELECT * FROM rounds WHERE review=? ORDER BY number DESC", number)
        ]
        body += "<h2>Rounds</h2>" + table(["", "Commit", "Result", "Started", "Summary"], rounds, "None yet.")
        body += "<h2>Findings</h2>"
        findings = query("SELECT * FROM findings WHERE review=? ORDER BY state<>'open', number", number)
        for f in findings:
            state = f["state"].replace("_", " ")
            body += f'<div class="finding"><h3>{label(f["number"])}: {escape(f["title"])}</h3>'
            body += f'<p class="dim">{sort_of(dict(f))}, {state} · {escape(f["location"])}</p>'
            for name, key in (("Evidence", "evidence"), ("Impact", "impact"), ("Suggested fix", "fix")):
                body += f"<p><b>{name}.</b> {escape(f[key])}</p>"
            notes = query(
                "SELECT r.number, 0 AS answer, e.disposition AS what, e.note FROM finding_events e JOIN rounds r ON r.id=e.round"
                " WHERE finding=? UNION ALL SELECT r.number, 1, CASE later WHEN 1 THEN 'left for later' ELSE 'explained' END,"
                " a.reason FROM answers a JOIN rounds r ON r.id=a.round WHERE finding=? ORDER BY 1, 2",
                f["id"],
                f["id"],
            )
            for e in notes:
                words = f"Round {e['number']}, {e['what'].replace('_', ' ')}: {e['note']}"
                body += f'<p class="dim">{escape(words)}</p>'
            body += "</div>"
        return page(title, body if findings else body + '<p class="dim">None.</p>')

    def same_site(request: Request) -> bool:
        """Only this page's own buttons may change something, not another site open in the same browser."""
        origin = request.headers.get("origin")
        return bool(origin) and urlsplit(origin).netloc == request.headers.get("host")

    def refuse(words: str, status: int) -> HTMLResponse:
        return page("Nothing changed", f'<p>{escape(words)}</p><p><a href="/">All reviews</a></p>', status)

    def retry(request: Request):
        if not same_site(request):
            return refuse("Use the button on the page.", 403)
        if not service.store.retry_failed(request.path_params["id"]):
            return refuse("This review isn't waiting for a retry any more.", 409)
        return RedirectResponse(f"/reviews/{request.path_params['id']}", 303)

    def resume(request: Request):
        if not same_site(request):
            return refuse("Use the button on the page.", 403)
        number = request.path_params["id"]
        if not service.paused(number):
            return refuse("This review isn't paused.", 409)
        service.store.resume(number)
        return RedirectResponse(f"/reviews/{number}", 303)

    async def full(request: Request):
        if not same_site(request):
            return refuse("Use the button on the page.", 403)
        body = b""
        async for part in request.stream():
            body += part
            if len(body) > 50_000:
                return refuse("That text is too long.", 413)
        form = {k: v[0] for k, v in parse_qs(body.decode(errors="replace")).items()}
        made = await asyncio.to_thread(
            service.start_full, form.get("repo", ""), form.get("branch", ""), form.get("focus", "")
        )
        return refuse(made, 409) if isinstance(made, str) else RedirectResponse(f"/reviews/{made}", 303)

    def checkup(request: Request):
        if not same_site(request):
            return refuse("Use the button on the page.", 403)
        service.checkup_wanted = True
        return RedirectResponse("/", 303)

    def stop_keeping(request: Request):
        if not same_site(request):
            return refuse("Use the button on the page.", 403)
        service.store.db.execute("DELETE FROM retained WHERE id=?", (request.path_params["id"],))
        return RedirectResponse("/", 303)

    def accept(request: Request):
        if not same_site(request):
            return refuse("Use the button on the page.", 403)
        if not service.accept(request.path_params["id"]):
            return refuse("This incident is already closed.", 409)
        return RedirectResponse("/", 303)

    def reopen(request: Request):
        if not same_site(request):
            return refuse("Use the button on the page.", 403)
        if not service.store.reopen_risk(request.path_params["id"]):
            return refuse("This risk isn't accepted any more.", 409)
        return RedirectResponse("/", 303)

    return Starlette(
        routes=[
            Route("/", home),
            Route("/checkup", checkup, methods=["POST"]),
            Route("/retained/{id:int}/stop", stop_keeping, methods=["POST"]),
            Route("/full", full, methods=["POST"]),
            Route("/reviews/{id:int}", review),
            Route("/reviews/{id:int}/retry", retry, methods=["POST"]),
            Route("/reviews/{id:int}/continue", resume, methods=["POST"]),
            Route("/risks/{id:int}/reopen", reopen, methods=["POST"]),
            Route("/incidents/{id:int}/accept", accept, methods=["POST"]),
        ],
        # Another site's name can be made to point here, and would then pass for this page's own.
        middleware=[Middleware(TrustedHostMiddleware, allowed_hosts=service.config.web_hosts)],
    )
