"""Client for Switchboard's task intake (GENERIC-TASK-INTAKE.md in that repository)."""

import httpx


class Busy(Exception):
    def __init__(self, retry_after: int):
        super().__init__(f"Switchboard has no capacity, retry in {retry_after}s")
        self.retry_after = retry_after


class Unknown(Exception):
    """The launch may have happened. Look the task up before trying again."""

    def __init__(self, task: str | None):
        super().__init__(f"The outcome of the launch is unknown (task {task})")
        self.task = task


class Switchboard:
    def __init__(self, url: str, key: str, source: str = "code-review", transport=None):
        self.source = source
        self.http = httpx.Client(
            base_url=url,
            headers={"Authorization": f"Bearer {key}", "X-Switchboard-Source": source},
            timeout=60,
            transport=transport,
        )

    def launch(self, **request) -> dict:
        try:
            response = self.http.post("/tasks", json={"source": self.source, **request})
        except httpx.ConnectError:
            raise
        except httpx.TransportError:
            raise Unknown(None) from None
        if response.status_code == 429:
            raise Busy(int(response.headers.get("Retry-After", 5)))
        if response.status_code == 502:
            raise Unknown(response.json().get("id"))
        if response.status_code == 409:  # the same request launched before
            detail = response.json()["detail"]
            return {"id": detail["taskId"], "sessionId": detail["sessionId"], "duplicate": True}
        response.raise_for_status()
        return response.json()

    def task(self, task: str) -> dict | None:
        """The task as it is now, or None if Switchboard doesn't know it."""
        response = self.http.get(f"/tasks/{task}")
        return None if response.status_code == 404 else response.raise_for_status().json()

    def deliver(self, task: str, session: str, content: str, key: str, mode: str = "active") -> dict:
        body = {"mode": mode, "content": content, "idempotencyKey": key}
        return (
            self.http.post(f"/tasks/{task}/sessions/{session}/deliveries", json=body)
            .raise_for_status()
            .json()
        )

    def delivery(self, task: str, session: str, delivery: str) -> dict:
        path = f"/tasks/{task}/sessions/{session}/deliveries/{delivery}"
        return self.http.get(path).raise_for_status().json()

    def stop(self, task: str) -> None:
        response = self.http.delete(f"/sessions/{task}")
        if response.status_code != 404:  # what isn't there needs no stopping
            response.raise_for_status()
