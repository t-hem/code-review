"""The web page: reviews, their rounds and findings, and incidents. It has no login, like the other apps here, so it is
for the tailnet only."""

import time
from html import escape
from urllib.parse import urlsplit

from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse
from starlette.routing import Route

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
button { font: inherit; padding: .25rem .8rem; } form { display: inline; }
"""
WORDS = {
    "reviewing": "Under review",
    "clear": "Clear",
    "changes_requested": "Changes requested",
    "superseded": "Replaced by a newer commit",
    "failed": "Could not be completed",
}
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
            if r["origin"] != "ours":
                state = "Someone else's, not reviewed yet"
            elif r["state"] != "open":
                state = tone(r["state"], r["state"].capitalize())
            elif service.paused(r["id"]):
                state = tone("failed", "Paused after too many rounds")
            else:
                state = tone(last["state"], WORDS[last["state"]]) if last else "Waiting"
            name = f'<a href="/reviews/{r["id"]}">{escape(r["repo"])} #{r["pr"]}</a>'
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
        body += "<h2>Reviews</h2>" + table(
            ["Pull request", "State", "Round", "Last activity"], reviews, "No reviews yet."
        )
        body += "<h2>Projects</h2>" + table(["Repository", "Merging", "Reviewer"], projects, "No projects.")
        return page("Code Review", body)

    def review(request: Request) -> HTMLResponse:
        number = request.path_params["id"]
        found = query("SELECT * FROM reviews WHERE id=?", number)
        if not found:
            return page("Not found", '<p>There is no such review. <a href="/">All reviews</a></p>', 404)
        r, last = found[0], service.store.current_round(number)
        title = f"{r['repo']} #{r['pr']}"
        body = f'<p><a href="/">All reviews</a></p><h1>{escape(title)}</h1>'
        body += f'<p><a href="https://github.com/{escape(r["repo"])}/pull/{r["pr"]}">Pull request on GitHub</a></p>'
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
                tone(x["state"], WORDS[x["state"]]),
                when(x["created"]),
            ]
            + [escape(x["summary"] or "")]
            for x in query("SELECT * FROM rounds WHERE review=? ORDER BY number DESC", number)
        ]
        body += "<h2>Rounds</h2>" + table(["", "Commit", "Result", "Started", "Summary"], rounds, "None yet.")
        body += "<h2>Findings</h2>"
        findings = query("SELECT * FROM findings WHERE review=? ORDER BY state<>'open', number", number)
        for f in findings:
            state = f["state"].replace("_", " ")
            body += f'<div class="finding"><h3>{label(f["number"])}: {escape(f["title"])}</h3>'
            body += f'<p class="dim">{f["severity"]}, {state} · {escape(f["location"])}</p>'
            for name, key in (("Evidence", "evidence"), ("Impact", "impact"), ("Suggested fix", "fix")):
                body += f"<p><b>{name}.</b> {escape(f[key])}</p>"
            notes = query(
                "SELECT e.*, r.number FROM finding_events e JOIN rounds r ON r.id=e.round WHERE finding=? ORDER BY r.number",
                f["id"],
            )
            for e in notes:
                words = f"Round {e['number']}, {e['disposition'].replace('_', ' ')}: {e['note']}"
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

    def accept(request: Request):
        if not same_site(request):
            return refuse("Use the button on the page.", 403)
        if not service.accept(request.path_params["id"]):
            return refuse("This incident is already closed.", 409)
        return RedirectResponse("/", 303)

    return Starlette(
        routes=[
            Route("/", home),
            Route("/reviews/{id:int}", review),
            Route("/reviews/{id:int}/retry", retry, methods=["POST"]),
            Route("/reviews/{id:int}/continue", resume, methods=["POST"]),
            Route("/incidents/{id:int}/accept", accept, methods=["POST"]),
        ],
        # Another site's name can be made to point here, and would then pass for this page's own.
        middleware=[Middleware(TrustedHostMiddleware, allowed_hosts=service.config.web_hosts)],
    )
