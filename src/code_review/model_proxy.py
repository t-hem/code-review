"""The only way out of a reviewer's sandbox: requests to its model, with the login added on this side.

The reviewer holds a dummy key. This process, outside the sandbox, ends the TLS connection to the model's host, lets
only model requests through, and replaces the dummy key with the login of the installed Vibe. Everything else is refused.

It needs Vibe's own Python for the login, and -I, so that no file beside this one can stand in for a library:

    ~/.local/share/uv/tools/mistral-vibe/bin/python3 -I model_proxy.py PRIVATE SHARED --model zai-glm-5-3

PRIVATE holds the certificate's key and must never be visible in the sandbox. SHARED gets `proxy.sock` and `ca.pem`,
which is this machine's list of authorities plus the one made for this run (for SSL_CERT_FILE), and must be read-only
there. It prints `ready` once it listens and the login works. If it can't start, it prints one line on why and exits 1.
"""

import argparse
import asyncio
import contextlib
import datetime
import http.client
import json
import os
import signal
import socket
import ssl
import sys
import threading
from pathlib import Path

HOST = "api.mistral.ai"
PATH = "/v1/chat/completions"
PASSED = {"accept", "accept-encoding", "content-type", "user-agent", "x-affinity"}  # from the reviewer
DROPPED = {"connection", "content-length", "keep-alive", "set-cookie", "transfer-encoding"}  # from the answer
HEAD_LIMIT = 65536
BODY_LIMIT = 8 * 1024 * 1024  # a whole conversation, many times over
AT_ONCE = 32
CLIENT_TIMEOUT = 60  # without a sign of life
ASKING_TIMEOUT = 60  # for a whole request to arrive, however slowly it trickles in
MODEL_TIMEOUT = 600  # between two pieces of an answer; a model can think for a while before the first


class NoLogin(Exception):
    """There is no usable login. The text is safe to show."""


class Refused(Exception):
    def __init__(self, why: str, status: str = "403 Forbidden"):
        super().__init__(why)
        self.status = status


class BrokeOff(Exception):
    """The model's host stopped in the middle of an answer."""


class VibeLogin:
    """The login of the installed Vibe, from its own code. That also renews it, under a lock that all Vibes share."""

    def __init__(self):
        try:
            from vibe.core.platform_auth import PlatformCredentialSnapshot, PlatformCredentialTarget
            from vibe.setup.auth._cli_oidc_platform_credentials import (
                CliOidcPlatformCredentialProvider,
                default_cli_tenant_resolver,
            )

            self.usable, self.target = PlatformCredentialSnapshot, PlatformCredentialTarget(f"https://{HOST}")
            self.provider = CliOidcPlatformCredentialProvider(default_cli_tenant_resolver())
        except Exception as error:  # noqa: BLE001 - this is private code of Vibe, which can change in any way
            raise NoLogin(f"this version of Vibe has no login I can use ({type(error).__name__})") from None
        self.loop = asyncio.new_event_loop()
        threading.Thread(target=self.loop.run_forever, daemon=True).start()

    def _ask(self, question):
        try:
            found = asyncio.run_coroutine_threadsafe(question, self.loop).result(60)
        except Exception as error:  # noqa: BLE001 - its text could hold a token
            raise NoLogin(f"Vibe's login failed ({type(error).__name__})") from None
        if not isinstance(found, self.usable):
            raise NoLogin(
                f"Vibe's login is not usable ({getattr(found, 'reason', 'unknown')}); sign in to Vibe"
            )
        return found

    def get(self):
        """Something with `headers`."""
        return self._ask(self.provider.resolve(self.target))

    def renew(self, refused):
        """A login to use instead of one that the model's host didn't accept."""
        return self._ask(
            self.provider.reject(self.target, observed=refused.identity, reason="http_unauthorized")
        )


def certificate(private: Path, shared: Path) -> ssl.SSLContext:
    """Make an authority for this run only, good for the model's host only. Its key is never written anywhere."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    now = datetime.datetime.now(datetime.UTC)
    ca_key, key = ec.generate_private_key(ec.SECP256R1()), ec.generate_private_key(ec.SECP256R1())
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Code Review sandbox")])

    def build(name, public, usage):
        builder = x509.CertificateBuilder(ca_name, name, public, x509.random_serial_number())
        builder = builder.not_valid_before(now - datetime.timedelta(minutes=5))
        builder = builder.not_valid_after(now + datetime.timedelta(days=7))
        for extension, critical in usage:
            builder = builder.add_extension(extension, critical)
        return builder.sign(ca_key, hashes.SHA256())

    identifier = x509.SubjectKeyIdentifier.from_public_key(ca_key.public_key())
    signs = x509.KeyUsage(False, False, False, False, False, True, True, False, False)
    ca = build(
        ca_name,
        ca_key.public_key(),
        [
            (x509.BasicConstraints(ca=True, path_length=0), True),
            (x509.NameConstraints([x509.DNSName(HOST)], None), True),
            (signs, True),
            (identifier, False),
        ],
    )
    own = build(
        x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, HOST)]),
        key.public_key(),
        [
            (x509.SubjectAlternativeName([x509.DNSName(HOST)]), False),
            (x509.BasicConstraints(ca=False, path_length=None), True),
            (x509.AuthorityKeyIdentifier.from_issuer_subject_key_identifier(identifier), False),
        ],
    )
    pem = serialization.Encoding.PEM
    file = private / "key.pem"
    with open(os.open(file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "wb") as out:
        out.write(
            key.private_bytes(pem, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
            + own.public_bytes(pem)
        )
    known = ssl.get_default_verify_paths().cafile or "/etc/ssl/certs/ca-certificates.crt"
    authorities = Path(known).read_bytes() if Path(known).exists() else b""
    (shared / "ca.pem").write_bytes(authorities + b"\n" + ca.public_bytes(pem))
    context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    context.load_cert_chain(file)
    context.set_alpn_protocols(["http/1.1"])
    file.unlink()  # it is loaded, so nothing needs the file any more
    return context


def read_head(stream) -> tuple[str, dict[str, str]]:
    """The first line and the headers of a request."""
    lines, size = [], 0
    while True:
        line = stream.readline(HEAD_LIMIT)
        size += len(line)
        if size >= HEAD_LIMIT:
            raise Refused("too long a head")
        if not line.endswith(b"\n"):
            raise EOFError
        if not line.strip():
            break
        lines.append(line.decode("latin1").rstrip("\r\n"))
    headers = {}
    for line in lines[1:]:
        name, _, value = line.partition(":")
        headers[name.strip().lower()] = value.strip()
    return (lines[0] if lines else ""), headers


def read_body(stream, headers: dict[str, str]) -> bytes:
    try:
        if "chunked" in headers.get("transfer-encoding", "").lower():
            body = b""
            while size := int(stream.readline(100).split(b";")[0], 16):
                if size < 0 or len(body) + size > BODY_LIMIT:
                    raise Refused("too large a request")
                body += stream.read(size)
                stream.readline(100)
            return body
        size = int(headers.get("content-length", "0"))
    except ValueError:
        raise Refused("a request I can't read") from None
    if not 0 <= size <= BODY_LIMIT:
        raise Refused("too large a request")
    return stream.read(size)


class Proxy:
    def __init__(self, login, context, models, requests, megabytes, connect=None, say=None):
        self.login, self.context, self.models = login, context, set(models)
        self.requests, self.bytes = requests, megabytes * 1024 * 1024  # what is left for this session
        self.connect = connect or (lambda: http.client.HTTPSConnection(HOST, timeout=MODEL_TIMEOUT))
        self.say = say or (lambda text: print(text, file=sys.stderr, flush=True))
        self.lock, self.places = threading.Lock(), threading.BoundedSemaphore(AT_ONCE)
        self.reading = threading.Lock()  # one body at a time, since parsing takes several times its size

    def serve(self, listener: socket.socket) -> None:
        while True:
            client = listener.accept()[0]
            self.places.acquire()
            threading.Thread(target=self._one, args=(client,), daemon=True).start()

    def _one(self, client: socket.socket) -> None:
        try:
            client.settimeout(CLIENT_TIMEOUT)
            # The deadline works on a copy of the socket, since the TLS that follows takes over the first one.
            with client, client.dup() as same:
                late = threading.Timer(ASKING_TIMEOUT, self._hang_up, args=(same,))
                late.daemon = True
                late.start()
                try:
                    self._tunnel(client, late)
                finally:
                    late.cancel()
        except BrokeOff as error:
            self.say(f"the model's answer broke off ({error})")
        except (OSError, EOFError):
            pass  # the reviewer's side hung up, which Vibe does all the time
        except Exception as error:  # noqa: BLE001 - its text could hold what must not be logged
            self.say(f"failed ({type(error).__name__})")
        finally:
            self.places.release()

    @staticmethod
    def _hang_up(client: socket.socket) -> None:
        with contextlib.suppress(OSError):
            client.shutdown(socket.SHUT_RDWR)

    def _refuse(self, client, error: Refused) -> None:
        self.say(f"refused: {error}")
        client.sendall(f"HTTP/1.1 {error.status}\r\nContent-Length: 0\r\nConnection: close\r\n\r\n".encode())

    def _tunnel(self, client: socket.socket, late: threading.Timer) -> None:
        # Unbuffered, so that nothing of the TLS that follows is read here.
        with client.makefile("rb", buffering=0) as stream:
            try:
                line, _ = read_head(stream)
                if line.split(" ")[:2] != ["CONNECT", f"{HOST}:443"]:
                    raise Refused(ascii(line[:120]))
            except Refused as error:
                return self._refuse(client, error)
        client.sendall(b"HTTP/1.1 200 OK\r\n\r\n")
        with self.context.wrap_socket(client, server_side=True) as inner, inner.makefile("rb") as stream:
            try:
                self._forward(inner, stream, late)
            except Refused as error:
                self._refuse(inner, error)
            except NoLogin as error:
                self._refuse(inner, Refused(str(error), "502 Bad Gateway"))
            inner.unwrap()

    def _forward(self, inner, stream, late) -> None:
        line, headers = read_head(stream)
        if line.split(" ")[:2] != ["POST", PATH]:
            raise Refused(ascii(line.split("?")[0][:120]))
        body = read_body(stream, headers)
        late.cancel()
        body = self._checked(body)
        kept = {name: value for name, value in headers.items() if name in PASSED}
        if not all(value.isprintable() for value in kept.values()):
            raise Refused("a header with control characters")
        login = self.login.get()
        for again in (True, False):
            upstream = self.connect()
            try:
                try:
                    upstream.request("POST", PATH, body, {**kept, **login.headers})
                    answer = upstream.getresponse()
                except (OSError, http.client.HTTPException) as error:
                    why = f"the model's host doesn't answer ({type(error).__name__})"
                    raise Refused(why, "502 Bad Gateway") from None
                if answer.status == 401 and again:
                    login = self.login.renew(login)
                    continue
                return self._answer(inner, answer)
            finally:
                upstream.close()

    def _checked(self, body: bytes) -> bytes:
        """The request as it goes out. It is written anew, so that what was checked is what the host reads."""
        with self.lock:
            if self.requests < 1 or self.bytes < len(body):
                raise Refused("this session has used up its limit", "429 Too Many Requests")
            self.requests -= 1
            self.bytes -= len(body)
        with self.reading:
            return self._rewritten(body)

    def _rewritten(self, body: bytes) -> bytes:
        try:
            asked = json.loads(body)
        except (ValueError, RecursionError):
            asked = None
        if not isinstance(asked, dict):
            raise Refused("a request I can't read")
        if asked.get("model") not in self.models:
            raise Refused(f"model {ascii(asked.get('model'))[:80]}")
        if asked.get("n") not in (None, 1):
            raise Refused("more than one answer at once")
        return json.dumps(asked).encode()

    @staticmethod
    def _answer(inner, answer) -> None:
        """Pass the answer on as it comes, in chunks, so that one that breaks off is not taken for a whole one."""
        head = [f"HTTP/1.1 {answer.status} {answer.reason}"]
        head += [f"{name}: {value}" for name, value in answer.getheaders() if name.lower() not in DROPPED]
        inner.sendall(
            "\r\n".join([*head, "Transfer-Encoding: chunked", "Connection: close", "", ""]).encode("latin1")
        )
        while True:
            try:
                piece = answer.read1(65536)
            except (OSError, http.client.HTTPException) as error:
                raise BrokeOff(type(error).__name__) from None
            if not piece:
                break
            inner.sendall(b"%x\r\n%s\r\n" % (len(piece), piece))
        if answer.length:  # read1 doesn't say that the host stopped early
            raise BrokeOff("too short")
        inner.sendall(b"0\r\n\r\n")


def listen(shared: Path) -> socket.socket:
    path = shared / "proxy.sock"
    path.unlink(missing_ok=True)
    listener = socket.socket(socket.AF_UNIX)
    listener.bind(str(path))
    path.chmod(0o600)
    listener.listen(64)
    return listener


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("private", type=Path)
    parser.add_argument("shared", type=Path)
    parser.add_argument(
        "--model", action="append", required=True, help="may be used; repeat for more than one"
    )
    parser.add_argument("--requests", type=int, default=500, help="for the whole session")
    parser.add_argument("--megabytes", type=int, default=300, help="of requests, for the whole session")
    args = parser.parse_args()
    signal.signal(signal.SIGTERM, lambda *_: os._exit(0))
    try:
        login = VibeLogin()
        login.get()
        context = certificate(args.private, args.shared)
        listener = listen(args.shared)
    except NoLogin as error:
        print(f"No model for the reviewer: {error}", flush=True)
        return 1
    except Exception as error:  # noqa: BLE001 - one plain line, whatever it was
        why = error.strerror if isinstance(error, OSError) else ""
        print(f"The model proxy can't start: {why or type(error).__name__}", flush=True)
        return 1
    print("ready", flush=True)
    Proxy(login, context, args.model, args.requests, args.megabytes).serve(listener)
    return 0


if __name__ == "__main__":
    sys.exit(main())
