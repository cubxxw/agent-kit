#!/usr/bin/env python3
"""Private-profile native QA entry. Never prints credentials or raw UI trees."""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import http.cookiejar
import json
import os
import plistlib
import platform
import re
import shutil
import subprocess
import struct
import stat
import sys
import time
import uuid
from pathlib import Path
from urllib import error, parse, request


class QAError(Exception):
    pass


def private_json(path, value):
    path = Path(path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = path.with_name(path.name + "." + str(os.getpid()) + ".tmp")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w") as out:
            json.dump(value, out, ensure_ascii=False, indent=2)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def validate_profile(p):
    if any(key in p for key in ("password", "access_token", "refresh_token", "token")):
        raise QAError("plaintext credentials are not allowed in a profile")
    u = parse.urlsplit(p.get("server", ""))
    if u.scheme != "https" or not u.hostname or u.username or u.password or u.query or u.fragment or u.path not in ("", "/"):
        raise QAError("profile must pin one HTTPS server origin without redirects or URL credentials")
    if p.get("kind") not in ("leafhour", "tormie", "supabase"):
        raise QAError("unsupported authentication adapter")
    try:
        uuid.UUID(p["expected_user_id"])
        uuid.UUID(p["simulator_id"])
    except (ValueError, KeyError, TypeError):
        raise QAError("profile needs pinned account and simulator UUIDs") from None
    if not re.fullmatch(r"[^\s@]+@[^\s@]+", p.get("email", "")):
        raise QAError("profile needs a dedicated testing email")
    if not re.fullmatch(r"[A-Za-z0-9.-]+", p.get("bundle_id", "")):
        raise QAError("profile needs an exact installed application identifier")
    if not all(p.get("credential", {}).get(k) for k in ("service", "account")):
        raise QAError("profile needs an OS keychain reference")
    if any("PASSWORD" in k.upper() or "TOKEN" in k.upper() for k in p.get("launch_env", {})):
        raise QAError("launch environments cannot contain passwords or session tokens")
    return p


def validate_project_name(name):
    if not isinstance(name, str) or not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", name):
        raise QAError("project names must be simple lowercase identifiers")


class NoRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class HTTP:
    def __init__(self, p):
        self.origin = p["server"].rstrip("/")
        handlers = [request.HTTPCookieProcessor(http.cookiejar.CookieJar()), NoRedirect()]
        if p.get("bypass_proxy"):
            handlers.append(request.ProxyHandler({}))
        self.opener = request.build_opener(*handlers)

    def __call__(self, path, body=None, headers=None):
        if not path.startswith("/") or path.startswith("//"):
            raise QAError("refusing an unpinned request")
        h = {"Accept": "application/json", **(headers or {})}
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            h["Content-Type"] = "application/json"
        req = request.Request(self.origin + path, data=data, headers=h)
        try:
            with self.opener.open(req, timeout=20) as reply:
                raw = reply.read(200000)
                try:
                    payload = json.loads(raw) if raw else {}
                except ValueError:
                    payload = None
                return reply.status, payload
        except error.HTTPError as exc:
            return exc.code, {}
        except (OSError, ValueError):
            raise QAError("authentication server could not be reached securely") from None


def check_credentials(p, password, transport=None):
    validate_profile(p)
    send = transport or HTTP(p)
    kind = p["kind"]
    if kind == "leafhour":
        login, session, logout = "/api/auth/password", "/api/auth/session", "/api/auth/logout"
        headers = {"Origin": p["server"].rstrip("/")}
        body = {"email": p["email"], "password": password, "client": "ios"}
    elif kind == "tormie":
        login, session, logout = "/api/v1/auth/email/login", "/api/v1/auth/session", "/api/v1/auth/logout"
        headers = {}
        body = {"email": p["email"], "password": password, "client": "native"}
    else:
        login, session, logout = "/auth/v1/token?grant_type=password", "/auth/v1/user", "/auth/v1/logout?scope=local"
        headers = {"apikey": p.get("anon_key", "")}
        if not headers["apikey"]:
            raise QAError("Supabase public client configuration is missing")
        body = {"email": p["email"], "password": password}
    if kind == "leafhour": headers["X-Reader-Owner"] = p["expected_user_id"]
    if kind == "tormie": headers["X-Tormie-User-ID"] = p["expected_user_id"]
    issued = False
    def same(value):
        return isinstance(value, dict) and isinstance(value.get("id"), str) and isinstance(value.get("email"), str) and value["id"].lower() == p["expected_user_id"].lower() and value["email"].lower() == p["email"].lower()
    try:
        status, result = send(login, body, headers)
        issued = status == 200
        if status != 200:
            raise QAError("test password was rejected" if status in (400, 401, 403) else "authentication request failed (HTTP %s)" % status)
        if not isinstance(result, dict): raise QAError("authentication response was malformed")
        user = result.get("user")
        access = result.get("access_token")
        if isinstance(access, str) and access:
            headers["Authorization"] = "Bearer " + access
        if isinstance(user, dict) and isinstance(user.get("id"), str):
            if kind == "leafhour": headers["X-Reader-Owner"] = user["id"]
            if kind == "tormie": headers["X-Tormie-User-ID"] = user["id"]
        if not same(user):
            raise QAError("server identity differs from the pinned test account")
        status, restored = send(session, headers=headers)
        verified = restored if kind == "supabase" else restored.get("user") if isinstance(restored, dict) else None
        if status != 200 or not same(verified):
            raise QAError("server session identity readback failed")
        return {"user_id": p["expected_user_id"], "email": p["email"], "server_identity_verified": True}
    finally:
        if issued:
            try:
                cleanup, _ = send(logout, {}, headers)
                if cleanup not in (200, 204):
                    raise QAError("temporary verification session cleanup failed")
            except QAError:
                raise
            except Exception:
                raise QAError("temporary verification session cleanup could not be confirmed") from None


def keychain_password(p):
    ref = p["credential"]
    try:
        result = subprocess.run(["/usr/bin/security", "find-generic-password", "-s", ref["service"], "-a", ref["account"], "-w"], capture_output=True, text=True, timeout=20)
    except subprocess.TimeoutExpired:
        raise QAError("keychain access is awaiting system approval or is unavailable in this security session") from None
    if result.returncode or not result.stdout:
        raise QAError("dedicated test credential is missing or the keychain is locked")
    return result.stdout.rstrip("\n")


def command(args, *, env=None, timeout=40):
    try:
        result = subprocess.run(args, capture_output=True, text=True, env=env, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        raise QAError("required local tool is unavailable or timed out: " + Path(args[0]).name) from None
    if result.returncode:
        raise QAError("local operation failed: " + Path(args[0]).name + " " + args[1])
    return result.stdout


class UI:
    def __init__(self, device, executable="axe"):
        self.device, self.executable = device, executable

    def tree(self):
        end = time.monotonic() + 12
        while True:
            try:
                raw = command([self.executable, "describe-ui", "--udid", self.device])
                break
            except QAError:
                if time.monotonic() >= end: raise
                time.sleep(0.4)
        try:
            value = json.loads(raw)
        except ValueError:
            raise QAError("UI inspection did not return a readable accessibility tree") from None
        items = []
        def visit(node, parents):
            if isinstance(node, dict):
                chain = parents
                if any(k in node for k in ("AXLabel", "AXUniqueId", "type")):
                    index = len(items)
                    items.append({**node, "_path": index, "_parents": parents})
                    chain = parents + [index]
                for child in node.values():
                    if isinstance(child, (list, dict)): visit(child, chain)
            elif isinstance(node, list):
                for child in node: visit(child, parents)
        visit(value, [])
        return items

    @staticmethod
    def matches(item, selector):
        keys = {"id": "AXUniqueId", "label": "AXLabel", "value": "AXValue", "type": "type"}
        return bool(selector) and all(str(item.get(keys.get(k, k), "")) == str(v) for k, v in selector.items())

    def find(self, selector, items=None):
        matches = [x for x in (items if items is not None else self.tree()) if self.matches(x, selector)]
        if "type" not in selector:
            controls = [x for x in matches if x.get("type") in ("Button", "PopUpButton", "MenuButton", "MenuItem", "TextField", "SecureTextField", "RadioButton", "Switch", "CheckBox", "Slider")]
            if controls: return max(controls, key=lambda x: len(x.get("_parents", [])))
        return max(matches, key=lambda x: len(x.get("_parents", []))) if matches else None

    def wait(self, selector, timeout=15):
        end = time.monotonic() + timeout
        while True:
            found = self.find(selector)
            if found is not None: return found
            if time.monotonic() >= end: return None
            time.sleep(0.4)

    def tap(self, selector, timeout=10, optional=False):
        end = time.monotonic() + timeout
        item = self.wait(selector, timeout)
        while item is not None and item.get("enabled") is False and time.monotonic() < end:
            time.sleep(0.3)
            item = self.find(selector)
        if item is None or item.get("enabled") is False:
            if optional: return False
            raise QAError("required UI control did not appear: " + str(selector))
        args = [self.executable, "tap", "--udid", self.device]
        for k, v in selector.items():
            args += ["--" + ("element-type" if k == "type" else k), str(v)]
        if "type" not in selector and item.get("type"):
            args += ["--element-type", item["type"]]
        candidates = [x for x in self.tree() if self.matches(x, selector) and x.get("type") == item.get("type")]
        if len(candidates) > 1:
            # Modal sheets can leave identically named parent toolbar buttons
            # in the tree. Use the observed foreground element, not a fixed tap.
            item = max(candidates, key=lambda x: len(x.get("_parents", [])))
            frame = item.get("frame") or {}
            if not frame.get("width") or not frame.get("height"): raise QAError("ambiguous UI control has no actionable frame")
            args = [self.executable, "tap", "--udid", self.device, "-x", str(frame["x"] + frame["width"] / 2), "-y", str(frame["y"] + frame["height"] / 2)]
        try:
            command(args)
        except QAError:
            raise QAError("UI control could not be activated: " + str(selector)) from None
        time.sleep(0.8)
        return True

    def type_secret(self, value):
        try:
            result = subprocess.run([self.executable, "type", "--stdin", "--udid", self.device], input=value, text=True, capture_output=True, timeout=30)
        except (OSError, subprocess.TimeoutExpired):
            raise QAError("secure UI input timed out") from None
        if result.returncode:
            raise QAError("secure UI input failed; tool output was suppressed")

    def fill(self, selector, value, secret=False):
        self.tap(selector)
        command([self.executable, "key-combo", "--modifiers", "227", "--key", "4", "--udid", self.device])
        self.type_secret(value)
        end = time.monotonic() + 8
        while True:
            field = self.find(selector) or {}
            actual = str(field.get("AXValue") or "")
            if actual == value or (secret and len(actual) == len(value) and actual and all(c in "•●*" for c in actual)):
                return
            if time.monotonic() >= end:
                raise QAError("native input field did not confirm secure text entry")
            time.sleep(0.4)

    def steps(self, steps):
        for step in steps:
            if step.get("if_absent") and self.find(step["if_absent"]) is not None:
                continue
            if step.get("if_present") and self.find(step["if_present"]) is None:
                continue
            action = step["action"]
            if action == "tap":
                self.tap(step["selector"], timeout=step.get("timeout", 6), optional=step.get("optional", False))
            elif action == "wait":
                if self.wait(step["selector"], step.get("timeout", 20)) is None:
                    raise QAError("expected page did not appear")
            elif action == "wait_gone":
                end = time.monotonic() + step.get("timeout", 60)
                while self.find(step["selector"]) is not None:
                    if time.monotonic() >= end:
                        raise QAError("previous UI state did not finish")
                    time.sleep(0.4)
            elif action == "gesture":
                app = next((x for x in self.tree() if x.get("type") == "Application"), {})
                frame = app.get("frame", {})
                command([self.executable, "gesture", step["preset"], "--screen-width", str(int(frame.get("width", 390))), "--screen-height", str(int(frame.get("height", 844))), "--udid", self.device])
                time.sleep(0.5)
            else:
                raise QAError("unsupported UI step")

    def navigate_account(self, steps, route):
        def ready():
            items = self.tree()
            return self.find(route["identity_anchor"], items) is not None or self.find(route["email_field"], items) is not None
        for attempt in range(2):
            if ready(): return
            try: self.steps(steps)
            except QAError:
                if attempt == 1: raise
            for _ in range(4):
                if ready(): return
                time.sleep(0.4)
        raise QAError("native account navigation did not settle")


class WatchState:
    def __init__(self, path):
        self.path = Path(path)
        try: self.data = json.loads(self.path.read_text())
        except (OSError, ValueError): self.data = {}

    def due(self, device, boot, now=None):
        now = time.time() if now is None else now
        previous = self.data.get(device, {})
        if previous.get("boot") != boot: return True
        return not previous.get("in_progress") and not previous.get("success") and previous.get("attempts", 0) < 3 and now - previous.get("at", 0) >= 300

    def begin(self, device, boot, now=None):
        self.record(device, boot, False, now)
        self.data[device]["in_progress"] = True
        private_json(self.path, self.data)

    def record(self, device, boot, success, now=None):
        old = self.data.get(device, {})
        attempts = old.get("attempts", 0) if old.get("boot") == boot else 0
        self.data[device] = {"boot": boot, "success": success, "at": time.time() if now is None else now, "attempts": attempts + (0 if old.get("boot") == boot and old.get("in_progress") else 1)}
        private_json(self.path, self.data)


def active_builds(selected_device=None, allow_other_simulator_tests=False):
    listed = subprocess.run(["/usr/bin/pgrep", "-x", "xcodebuild"], capture_output=True, text=True)
    if listed.returncode != 0: return False
    for pid in listed.stdout.split():
        if not pid.isdigit(): continue
        proc = subprocess.run(["/bin/ps", "-p", pid, "-o", "state=,command="], capture_output=True, text=True)
        if proc.returncode or not proc.stdout.strip(): continue
        words = proc.stdout.split()
        if words[0].startswith("Z"): continue
        mutations = {"build", "test", "test-without-building", "build-for-testing", "archive", "clean", "analyze", "install", "-exportArchive"}
        metadata = {"-version", "-list", "-showsdks", "-showdestinations", "-showBuildSettings", "-find-executable", "-find-library"}
        if not mutations.intersection(words) and metadata.intersection(words): continue
        if allow_other_simulator_tests and selected_device and mutations.intersection(words) == {"test-without-building"}:
            destinations = re.findall(r"(?:^|\s)-destination(?:\s+|=)(.+?)(?=\s+-|\s+test-without-building(?:\s|$)|$)", proc.stdout)
            targets = [re.fullmatch(r"[\"']?(?:platform=iOS Simulator,)?id=([A-Fa-f0-9-]{36})[\"']?", x.strip()) for x in destinations]
            if targets and all(x and x[1].lower() != selected_device.lower() for x in targets): continue
        return True
    return False


class SharedLock:
    def __init__(self, path="/tmp/ios-automation.xcodebuild.lock", selected_device=None, allow_other_simulator_tests=False):
        self.path = Path(path)
        self.pid = os.getpid()
        self.selected_device = selected_device
        self.allow_other_simulator_tests = allow_other_simulator_tests

    def __enter__(self):
        if active_builds(self.selected_device, self.allow_other_simulator_tests):
            raise QAError("simulator is busy with an existing build; retry when it finishes")
        result = subprocess.run(["/usr/bin/shlock", "-p", str(self.pid), "-f", str(self.path)], capture_output=True)
        if result.returncode:
            raise QAError("simulator is reserved by another test session")
        return self

    def __exit__(self, *args):
        try:
            if self.path.read_text().strip() == str(self.pid): self.path.unlink()
        except OSError:
            pass


def same_device(first, second):
    return str(first).casefold() == str(second).casefold()


def enforce_device_policy(config, inventory, selected):
    if not config.get("allow_other_booted_devices", False) and any(d["state"] == "Booted" and not same_device(d["udid"], selected) for d in inventory):
        raise QAError("another simulator is already in use; it was left untouched")


def devices():
    return [d for group in json.loads(command(["xcrun", "simctl", "list", "devices", "available", "-j"]))["devices"].values() for d in group]


def installed_apps(device):
    raw = command(["xcrun", "simctl", "listapps", device])
    try:
        return plistlib.loads(raw.encode())
    except plistlib.InvalidFileException:
        converted = subprocess.run(["/usr/bin/plutil", "-convert", "json", "-o", "-", "-"], input=raw, text=True, capture_output=True)
        if converted.returncode:
            raise QAError("installed application inventory could not be decoded")
        return json.loads(converted.stdout)


def boot_identity(device):
    record = next((d for d in devices() if same_device(d["udid"], device)), {})
    if record.get("lastBootedAt"): return record["lastBootedAt"]
    return command(["xcrun", "simctl", "spawn", device, "launchctl", "managerpid"]).strip()


def visible_email(items, email, scope=None):
    if not scope: return False
    anchors = [x["_path"] for x in items if UI.matches(x, scope)]
    if not anchors: return False
    by_path = {x.get("_path"): x for x in items}
    local_candidates, direct_candidates = [], []
    for item in items:
        parents = item.get("_parents", [])
        if item.get("type") != "StaticText": continue
        if any("field" in str(by_path.get(x, {}).get("type", "")).lower() or by_path.get(x, {}).get("type") == "Button" for x in parents): continue
        label = str(item.get("AXLabel") or "").strip().casefold()
        if not re.fullmatch(r"[^\s@]+@[^\s@]+", label): continue
        if any(a in parents for a in anchors): direct_candidates.append(label)
        scores = [depth for a in anchors if by_path[a].get("type") == "Button"
                  for depth, ancestor in enumerate(by_path[a].get("_parents", []))
                  if ancestor in parents and by_path.get(ancestor, {}).get("type") in ("Group", "ScrollView", "Table", "Sheet", "Form")]
        if scores: local_candidates.append((max(scores), label))
    if direct_candidates: return set(direct_candidates) == {email.casefold()}
    if not local_candidates: return False
    nearest = max(score for score, _ in local_candidates)
    return {label for score, label in local_candidates if score == nearest} == {email.casefold()}


def native_digest(binary):
    binary = Path(binary)
    root = binary.parent.resolve()
    files = sorted(binary.parent.rglob("*")) if binary.parent.suffix == ".app" else [binary]
    digest = hashlib.sha256(b"agent-qa-native-v2\0")
    def frame(value):
        digest.update(len(value).to_bytes(8, "big")); digest.update(value)
    for path in files:
        if not path.resolve().is_relative_to(root):
            raise QAError("native bundle contains an external link")
        frame(str(path.relative_to(binary.parent)).encode())
        if path.is_symlink():
            digest.update(b"L"); frame(os.readlink(path).encode())
        elif path.is_dir(): digest.update(b"D")
        elif path.is_file():
            digest.update(b"F"); digest.update(path.stat().st_size.to_bytes(8, "big"))
            with path.open("rb") as source:
                for chunk in iter(lambda: source.read(1024 * 1024), b""): digest.update(chunk)
        else: raise QAError("native bundle contains an unsupported entry")
    return digest.hexdigest()


def qa_entitlements(bundle_id, original=None):
    if bundle_id != "$(AppIdentifierPrefix)$(PRODUCT_BUNDLE_IDENTIFIER)" and not re.fullmatch(r"[A-Za-z0-9.-]+", bundle_id): raise QAError("invalid native bundle identifier")
    values = dict(original or {})
    values.pop("com.apple.application-identifier", None)
    values.pop("com.apple.developer.team-identifier", None)
    values.update({"application-identifier": bundle_id, "keychain-access-groups": [bundle_id], "get-task-allow": True})
    return values


def simulated_entitlements(binary):
    """Read the Simulator's linked metadata, not the macOS host signature."""
    try:
        with Path(binary).open("rb") as source:
            header = source.read(32)
            base = 0
            if len(header) == 32 and struct.unpack_from("<I", header)[0] != 0xFEEDFACF:
                magic, architectures = struct.unpack_from(">II", header)
                if magic not in (0xCAFEBABE, 0xCAFEBABF) or architectures > 32: return {}
                width = 32 if magic == 0xCAFEBABF else 20
                source.seek(8)
                table = source.read(architectures * width)
                desired = 0x0100000C if platform.machine() in ("arm64", "aarch64") else 0x01000007
                for index in range(architectures):
                    offset = index * width
                    if struct.unpack_from(">I", table, offset)[0] == desired:
                        base = struct.unpack_from(">Q" if width == 32 else ">I", table, offset + 8)[0]
                        break
                if not base: return {}
                source.seek(base)
                header = source.read(32)
            if len(header) != 32 or struct.unpack_from("<I", header)[0] != 0xFEEDFACF: return {}
            count, size = struct.unpack_from("<II", header, 16)
            if count > 4096 or size > 1024 * 1024: raise QAError("invalid simulator executable load commands")
            commands = source.read(size)
            offset = 0
            for _ in range(count):
                if offset + 8 > len(commands): raise QAError("truncated simulator executable metadata")
                kind, length = struct.unpack_from("<II", commands, offset)
                if length < 8 or offset + length > len(commands): raise QAError("invalid simulator load command")
                if kind == 0x19 and length >= 72 and commands[offset + 8:offset + 24].rstrip(b"\0") == b"__TEXT":
                    sections = struct.unpack_from("<I", commands, offset + 64)[0]
                    if 72 + sections * 80 > length: raise QAError("invalid simulator section metadata")
                    for index in range(sections):
                        section = offset + 72 + index * 80
                        if commands[section:section + 16].rstrip(b"\0") == b"__entitlements":
                            payload_size = struct.unpack_from("<Q", commands, section + 40)[0]
                            position = struct.unpack_from("<I", commands, section + 48)[0]
                            if payload_size > 1024 * 1024: raise QAError("simulator entitlement metadata is too large")
                            source.seek(base + position)
                            value = plistlib.loads(source.read(payload_size).rstrip(b"\0"))
                            return value if isinstance(value, dict) else {}
                offset += length
    except (OSError, ValueError, plistlib.InvalidFileException, struct.error):
        raise QAError("simulator entitlement metadata could not be read") from None
    return {}


def read_entitlements(app):
    result = subprocess.run(["/usr/bin/codesign", "-d", "--entitlements", ":-", str(app)], capture_output=True)
    try: return plistlib.loads(result.stdout)
    except (plistlib.InvalidFileException, ValueError): return {}


def prepared_build_root(name):
    """Allocate cached app copies; configured external storage fails closed."""
    validate_project_name(name)
    settings = Path.home() / ".config/agent-qa/storage.json"
    try:
        settings.lstat()
    except FileNotFoundError:
        root = Path.home() / ".local/share/agent-qa/builds" / name / str(uuid.uuid4())
        root.mkdir(mode=0o700, parents=True)
        return root
    except OSError as failure:
        raise QAError("prepared app storage settings could not be inspected") from failure
    try:
        fd = os.open(settings, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as source:
            metadata = os.fstat(source.fileno())
            if (not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != os.getuid()
                    or metadata.st_mode & 0o077 or metadata.st_nlink != 1 or metadata.st_size > 16384):
                raise QAError("prepared app storage settings must be a private owned regular file")
            data = source.read(16385)
        if len(data) > 16384:
            raise QAError("prepared app storage settings are too large")
        config = json.loads(data)
        if not isinstance(config, dict) or set(config) != {"version", "private_root", "volume_uuid"} or type(config["version"]) is not int or config["version"] != 1:
            raise QAError("unsupported prepared app storage settings")
        if not isinstance(config["private_root"], str) or not isinstance(config["volume_uuid"], str):
            raise QAError("prepared app storage identity is invalid")
        root = Path(config["private_root"])
        if not root.is_absolute():
            raise QAError("prepared app storage needs an absolute private root")
        expected_uuid = str(uuid.UUID(config["volume_uuid"]))
    except (OSError, ValueError, TypeError) as failure:
        raise QAError("prepared app storage settings could not be verified") from failure
    guard = Path.home() / ".local/bin/dev-archive-store"
    try:
        checked = subprocess.run([sys.executable, str(guard), "check"], capture_output=True, text=True, timeout=20)
        if checked.returncode:
            raise QAError("prepared app storage unavailable; existing app and profile are unchanged")
        info = json.loads(checked.stdout)
        if (not isinstance(info, dict) or info.get("privateRoot") != str(root)
                or not isinstance(info.get("volumeUUID"), str)
                or str(uuid.UUID(info["volumeUUID"])) != expected_uuid
                or info.get("encrypted") is not True or info.get("ownersEnabled") is not True):
            raise QAError("prepared app storage identity differs from the registered private volume")
    except (OSError, ValueError, TypeError, subprocess.TimeoutExpired) as failure:
        raise QAError("prepared app storage could not be verified") from failure
    if root.is_symlink() or not root.is_dir() or root.resolve() != root:
        raise QAError("prepared app storage root is unavailable")
    volume = root.stat().st_dev
    for component in ("Caches", "agent-qa-builds", name):
        root = root / component
        try:
            root.mkdir(mode=0o700)
        except FileExistsError:
            pass
        metadata = root.lstat()
        if (root.is_symlink() or not stat.S_ISDIR(metadata.st_mode) or root.resolve() != root
                or metadata.st_dev != volume or metadata.st_uid != os.getuid() or metadata.st_mode & 0o022):
            raise QAError("prepared app cache path is not an owned directory on the verified volume")
    target = root / str(uuid.uuid4())
    target.mkdir(mode=0o700)
    if target.is_symlink() or target.resolve() != target or target.stat().st_dev != volume:
        raise QAError("prepared app cache allocation changed")
    return target


def prepare_build(config, config_path, name, source_app, reviewed_origin):
    validate_project_name(name)
    p = config["projects"][name]
    if reviewed_origin.rstrip("/") != p["server"].rstrip("/"):
        raise QAError("the reviewed native origin differs from the registered server")
    source_app = Path(source_app).expanduser().resolve()
    try: info = plistlib.loads((source_app / "Info.plist").read_bytes())
    except (OSError, ValueError, plistlib.InvalidFileException):
        raise QAError("source is not a readable native application bundle") from None
    if source_app.suffix != ".app" or info.get("CFBundleIdentifier") != p["bundle_id"]:
        raise QAError("source app does not match the registered test bundle")
    if not str(info.get("DTPlatformName", "")).endswith("simulator"):
        raise QAError("only simulator builds may receive local QA signing")
    for path in source_app.rglob("*"):
        if path.is_symlink() and not path.resolve().is_relative_to(source_app):
            raise QAError("source simulator bundle contains an external link")
    linked = simulated_entitlements(source_app / info.get("CFBundleExecutable", ""))
    identifier = linked.get("application-identifier", "")
    if not isinstance(identifier, str) or not (identifier == p["bundle_id"] or identifier.endswith("." + p["bundle_id"])) or identifier not in linked.get("keychain-access-groups", []):
        raise QAError("source needs linked simulator keychain entitlements; use agent-qa build with the reviewed project")
    with SharedLock(config.get("lock_file", "/tmp/ios-automation.xcodebuild.lock"), p["simulator_id"], config.get("allow_other_simulator_tests", False)):
        root = prepared_build_root(name)
        target = root / source_app.name
        shutil.copytree(source_app, target, symlinks=True)
        for path in target.rglob("*"):
            if path.is_symlink() and not path.resolve().is_relative_to(target):
                raise QAError("copied simulator bundle contains an external link; original files were preserved")
        # Xcode signs the host executable and links simulated entitlements
        # separately. Never put restricted iOS claims into the host signature.
        command(["/usr/bin/codesign", "--verify", "--deep", "--strict", str(target)], timeout=60)
        inventory = devices()
        device = next((d for d in inventory if same_device(d["udid"], p["simulator_id"])), None)
        if not device: raise QAError("registered simulator is unavailable")
        enforce_device_policy(config, inventory, device["udid"])
        if device["state"] != "Booted":
            command(["xcrun", "simctl", "boot", device["udid"]])
            command(["xcrun", "simctl", "bootstatus", device["udid"], "-b"], timeout=180)
        subprocess.run(["xcrun", "simctl", "terminate", device["udid"], p["bundle_id"]], capture_output=True)
        command(["xcrun", "simctl", "install", device["udid"], str(target)], timeout=180)
        installed = installed_apps(device["udid"])[p["bundle_id"]]
        binary = Path(parse.unquote(parse.urlsplit(installed["Bundle"]).path)) / installed["CFBundleExecutable"]
        p["native_binding"] = {"origin": p["server"], "sha256": native_digest(binary), "reviewed_at": time.time(), "simulator_qa_signing": True}
        p["prepared_app"] = str(target)
        private_json(Path(config_path).expanduser(), config)
        return {"project": name, "simulator_build_prepared": True, "keychain_entitlements": True, "native_binding_pinned": True}


def find_helper(name):
    found = shutil.which(name)
    if found: return found
    local = Path.home() / ".local/bin" / name
    return str(local) if local.is_file() and os.access(local, os.X_OK) else None


def generate_project(recipe, artifact):
    for args in recipe.get("prepare_commands", []):
        if not isinstance(args, list) or not args or not all(isinstance(x, str) for x in args):
            raise QAError("native resource preparation must use explicit argument lists")
        command(args, timeout=120)
    if not recipe.get("generate_spec"): return
    generator = find_helper("xcodegen")
    spec = Path(recipe["generate_spec"]).expanduser()
    project = Path(recipe["project"]).expanduser()
    if not generator or not spec.is_file(): raise QAError("registered native project generator is unavailable")
    if project.is_dir(): shutil.copytree(project, Path(artifact) / "original-project.xcodeproj", symlinks=True)
    command([generator, "generate", "--spec", str(spec), "--project", str(project.parent)], timeout=90)


def run_native_build(args, env, output, timeout=1800):
    process = subprocess.Popen(args, stdout=output, stderr=subprocess.STDOUT, env=env)
    try:
        return process.wait(timeout=timeout)
    except (subprocess.TimeoutExpired, KeyboardInterrupt):
        process.terminate()
        try: process.wait(timeout=30)
        except subprocess.TimeoutExpired:
            raise QAError("native build cleanup is still pending; the session owner and reservation were retained") from None
        raise QAError("native build interrupted; inspect its private artifact before retrying") from None


def perform_native_build(config, name, artifact):
    session = find_helper("dev-ios-session")
    if not session: raise QAError("native build session helper is unavailable")
    owned = subprocess.run([session, "is-owner"], capture_output=True)
    if owned.returncode: raise QAError("native resource generation requires an owned build session")
    artifact = Path(artifact).expanduser().resolve()
    intent_path = artifact / "build-intent.json"
    if intent_path.is_symlink() or intent_path.stat().st_mode & 0o077: raise QAError("native build intent is not private")
    intent = json.loads(intent_path.read_text())
    p = config["projects"][name]
    recipe = p["build"]
    if intent.get("project") != name or intent.get("bundle_id") != p["bundle_id"] or intent.get("source_project") != recipe["project"]:
        raise QAError("native build intent differs from its registered recipe")
    generate_project(recipe, artifact)
    args = ["xcodebuild", "-project", str(Path(recipe["project"]).expanduser()), "-scheme", recipe["scheme"],
            "-configuration", recipe.get("configuration", "Debug"), "-destination", "generic/platform=iOS Simulator", "-derivedDataPath", str(artifact / "DerivedData"), "-jobs", "2",
            "CODE_SIGNING_ALLOWED=YES", "CODE_SIGNING_REQUIRED=NO", "CODE_SIGN_IDENTITY=-", "CODE_SIGN_STYLE=Manual", "DEVELOPMENT_TEAM=", "ONLY_ACTIVE_ARCH=YES", "ARCHS=" + recipe.get("architecture", platform.machine()), "CODE_SIGN_ENTITLEMENTS=" + str(artifact / "SimulatorQA.entitlements"), "build"]
    if recipe.get("package_cache"):
        args[1:1] = ["-scmProvider", "system", "-onlyUsePackageVersionsFromResolvedFile",
                     "-disableAutomaticPackageResolution", "-skipPackageUpdates",
                     "-packageCachePath", str(Path(recipe["package_cache"]).expanduser())]
    return subprocess.call(args)


def build_project(config, config_path, name, reviewed_origin):
    validate_project_name(name)
    p = config["projects"][name]
    if reviewed_origin.rstrip("/") != p["server"].rstrip("/"): raise QAError("reviewed source origin differs from the registered server")
    recipe = p.get("build") or {}
    project, scheme = recipe.get("project"), recipe.get("scheme")
    if not project or not scheme or not Path(project).expanduser().is_dir(): raise QAError("private native project/scheme recipe is missing")
    build_device = config.get("build_simulator_id", p["simulator_id"])
    if not same_device(build_device, p["simulator_id"]) and any(same_device(d["udid"], p["simulator_id"]) and d["state"] == "Booted" for d in devices()):
        raise QAError("close the dedicated QA simulator before starting a resource-intensive native build")
    guard, session = find_helper("dev-storage-guard"), find_helper("dev-ios-session")
    if not guard or not session: raise QAError("native build requires the installed storage guard and simulator session helper")
    artifact = Path(command([guard, "new-artifact", "agent-qa-" + name]).strip())
    if not artifact.is_absolute() or not artifact.is_dir(): raise QAError("storage guard did not issue an artifact directory")
    entitlements = artifact / "SimulatorQA.entitlements"
    base_entitlements = {}
    if recipe.get("entitlements"):
        try: base_entitlements = plistlib.loads(Path(recipe["entitlements"]).expanduser().read_bytes())
        except (OSError, ValueError): raise QAError("registered base entitlements file could not be read") from None
    entitlements.write_bytes(plistlib.dumps(qa_entitlements("$(AppIdentifierPrefix)$(PRODUCT_BUNDLE_IDENTIFIER)", base_entitlements)))
    derived = artifact / "DerivedData"
    private_json(artifact / "build-intent.json", {"project": name, "bundle_id": p["bundle_id"], "source_project": recipe["project"]})
    args = [session, "run", "--udid", build_device, "--timeout", "30", "--", sys.executable, str(Path(__file__).resolve()), "--config", str(Path(config_path).expanduser()), "native-build", name, "--artifact", str(artifact)]
    env = {**os.environ, "IOS_XCODE_JOBS": "2", "IOS_AUTOMATION_LOCK_FILE": str(config.get("lock_file", "/tmp/ios-automation.xcodebuild.lock")), "PATH": str(Path.home() / ".local/bin") + os.pathsep + os.environ.get("PATH", "/usr/bin:/bin")}
    log = artifact / "build.log"
    state = Path(config.get("state_dir", Path.home() / ".local/state/agent-qa"))
    private_json(state / (name + "-build.json"), {"artifact": str(artifact), "status": "running", "at": time.time()})
    fd = os.open(log, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "w") as out:
        try: code = run_native_build(args, env, out)
        except QAError:
            private_json(state / (name + "-build.json"), {"artifact": str(artifact), "status": "interrupted", "at": time.time()})
            raise
    private_json(state / (name + "-build.json"), {"artifact": str(artifact), "exit": code, "at": time.time()})
    if code: raise QAError("native build failed; inspect its private build.log")
    products = derived / "Build/Products" / (recipe.get("configuration", "Debug") + "-iphonesimulator")
    matches = []
    for app in products.glob("*.app"):
        try: data = plistlib.loads((app / "Info.plist").read_bytes())
        except (OSError, ValueError): continue
        if data.get("CFBundleIdentifier") == p["bundle_id"]: matches.append(app)
    if len(matches) != 1: raise QAError("native build did not produce the registered app")
    return prepare_build(config, config_path, name, matches[0], reviewed_origin)


def close_devices(config):
    selected = sorted({p["simulator_id"] for p in config["projects"].values()})
    closed = []
    for device in selected:
        with SharedLock(config.get("lock_file", "/tmp/ios-automation.xcodebuild.lock"), device, config.get("allow_other_simulator_tests", False)):
            if any(same_device(d["udid"], device) and d["state"] == "Booted" for d in devices()):
                command(["xcrun", "simctl", "shutdown", device], timeout=120)
                closed.append(device)
    return {"qa_simulators_closed": closed, "data_preserved": True}


def verify_native_binding(p, binary):
    binding = p.get("native_binding") or {}
    if binding.get("origin", "").rstrip("/") != p["server"].rstrip("/"):
        raise QAError("native build has no reviewed binding to the pinned server")
    if not re.fullmatch(r"[0-9a-f]{64}", binding.get("sha256", "")):
        raise QAError("native build needs a reviewed executable fingerprint")
    try:
        digest = native_digest(binary)
    except OSError:
        raise QAError("registered native executable is unreadable") from None
    if digest != binding["sha256"]:
        raise QAError("installed app changed; review its backend binding before registering the new build")
    if p["kind"] == "tormie" and p.get("launch_env", {}).get("TORMIE_SERVICE_URL", "").rstrip("/") != p["server"].rstrip("/"):
        raise QAError("native service override differs from the pinned server")
    if p["kind"] == "supabase" and p.get("launch_env", {}).get("SUPABASE_URL", "").rstrip("/") != p["server"].rstrip("/"):
        raise QAError("native auth override differs from the pinned server")


def open_project(config, name, screen=None, _lock_held=False):
    validate_project_name(name)
    p = validate_profile(config["projects"][name])
    state_dir = Path(config.get("state_dir", Path.home() / ".local/state/agent-qa"))
    def stage(phase): private_json(state_dir / (name + "-progress.json"), {"project": name, "phase": phase, "at": time.time()})
    lock = contextlib.nullcontext() if _lock_held else SharedLock(config.get("lock_file", "/tmp/ios-automation.xcodebuild.lock"), p["simulator_id"], config.get("allow_other_simulator_tests", False))
    with lock:
        stage("selecting_simulator")
        inventory = devices()
        device = next((d for d in inventory if same_device(d["udid"], p["simulator_id"])), None)
        if device is None: raise QAError("registered simulator is unavailable")
        enforce_device_policy(config, inventory, device["udid"])
        if device["state"] != "Booted": command(["xcrun", "simctl", "boot", device["udid"]])
        command(["xcrun", "simctl", "bootstatus", device["udid"], "-b"], timeout=180)
        apps = installed_apps(device["udid"])
        app = apps.get(p["bundle_id"])
        if not app: raise QAError("registered test app is not installed; no unrelated build was substituted")
        bundle = Path(parse.unquote(parse.urlsplit(app.get("Bundle", "")).path))
        executable = app.get("CFBundleExecutable", "")
        if not bundle.is_absolute() or not re.fullmatch(r"[A-Za-z0-9_.-]+", executable):
            raise QAError("installed native executable identity is missing")
        verify_native_binding(p, bundle / executable)
        route = p["ui"]
        if not route.get("identity_anchor"):
            raise QAError("profile needs an authenticated account-surface scope")
        stage("checking_keychain")
        password = keychain_password(p)
        stage("checking_server_identity")
        proof = check_credentials(p, password)
        env = dict(os.environ)
        for k, v in p.get("launch_env", {}).items(): env["SIMCTL_CHILD_" + k] = str(v)
        stage("launching_app")
        if config.get("show_simulator", True):
            command(["/usr/bin/open", "-a", "Simulator", "--args", "-CurrentDeviceUDID", device["udid"]])
        command(["xcrun", "simctl", "launch", "--terminate-running-process", device["udid"], p["bundle_id"], *p.get("launch_args", [])], env=env)
        ui = UI(device["udid"], config.get("axe", "axe"))
        stage("opening_account_surface")
        ui.navigate_account(route.get("account_steps", []), route)
        entered = False
        account_ready = visible_email(ui.tree(), p["email"], route["identity_anchor"])
        email_field = None if account_ready else ui.wait(route["email_field"], route.get("login_probe_timeout", 8))
        if email_field is not None:
            stage("entering_credentials")
            value = str(email_field.get("AXValue") or "")
            if value not in ("", p["email"], route.get("email_placeholder", "Email"), "邮箱"):
                raise QAError("login form contains another identity; refusing to replace it silently")
            ui.steps(route.get("before_login_steps", []))
            if value != p["email"]: ui.fill(route["email_field"], p["email"])
            ui.fill(route["password_field"], password, secret=True)
            ui.tap(route["submit"])
            entered = True
            stage("waiting_for_native_login")
            ui.steps([{"action": "wait_gone", "selector": route["email_field"], "timeout": 65}])
            ui.navigate_account(route.get("after_login_steps", []), route)
        stage("verifying_native_account")
        anchor = route.get("identity_anchor")
        if anchor and ui.wait(anchor, 40) is None:
            raise QAError("native authenticated account surface did not appear")
        end = time.monotonic() + 30
        while not visible_email(ui.tree(), p["email"], anchor):
            if time.monotonic() > end:
                raise QAError("native account surface did not prove the configured test email")
            time.sleep(0.5)
        ui.steps(route.get("leave_account_steps", []))
        target = screen or p.get("default_screen", "home")
        if target in route.get("screens", {}): ui.steps(route["screens"][target])
        elif target != "home": raise QAError("requested page is not configured")
        result = {"project": name, "simulator_id": device["udid"], "bundle_id": p["bundle_id"],
                  "version": app.get("CFBundleShortVersionString"), "build": app.get("CFBundleVersion"),
                  "server_identity_verified": proof["server_identity_verified"], "native_ui_identity_verified": True,
                  "login": "password_entered" if entered else "session_reused", "screen": target, "at": time.time()}
        private_json(state_dir / (name + ".json"), result)
        selected = WatchState(state_dir / "selected.json")
        selected.data[device["udid"]] = name
        private_json(selected.path, selected.data)
        WatchState(state_dir / "watch.json").record(device["udid"], boot_identity(device["udid"]), True)
        stage("ready")
        return result


def watch_once(config):
    state_dir = Path(config.get("state_dir", Path.home() / ".local/state/agent-qa"))
    if (state_dir / "paused").exists(): return []
    if not config.get("allow_other_simulator_tests") and active_builds(): return []
    results = []
    for device in devices():
        if device["state"] != "Booted": continue
        choices = [name for name, p in config["projects"].items() if p.get("watch_boot") and same_device(p["simulator_id"], device["udid"])]
        if not choices: continue
        try:
            with SharedLock(config.get("lock_file", "/tmp/ios-automation.xcodebuild.lock"), device["udid"], config.get("allow_other_simulator_tests", False)):
                if (state_dir / "paused").exists(): continue
                selected = WatchState(state_dir / "selected.json").data
                state = WatchState(state_dir / "watch.json")
                fresh = next((d for d in devices() if same_device(d["udid"], device["udid"])), {})
                if fresh.get("state") != "Booted": continue
                boot = boot_identity(device["udid"])
                if not state.due(device["udid"], boot): continue
                name = selected.get(device["udid"], config.get("default_project", choices[0]))
                if name not in choices: name = choices[0]
                state.begin(device["udid"], boot)
                try:
                    result = open_project(config, name, _lock_held=True)
                    results.append(result)
                except (QAError, KeyError, TypeError) as exc:
                    state.record(device["udid"], boot, False)
                    result = {"project": name, "status": "failed", "error": str(exc) if isinstance(exc, QAError) else "incomplete registered UI configuration", "at": time.time()}
                    private_json(state_dir / "watch-error.json", result)
                    results.append(result)
        except QAError as exc:
            if "busy" in str(exc) or "reserved" in str(exc): continue
            raise
    return results


def load_config(path):
    path = Path(path).expanduser()
    try:
        if path.stat().st_mode & 0o077: raise QAError("private profile must have mode 600")
        config = json.loads(path.read_text())
    except (OSError, ValueError):
        raise QAError("private profile configuration is missing or unreadable") from None
    if config.get("schema_version") != 1 or not config.get("projects"):
        raise QAError("unsupported or empty profile configuration")
    if "state_dir" in config:
        state = Path(config["state_dir"]).expanduser()
        if not state.is_absolute(): raise QAError("state directory must be absolute")
        config["state_dir"] = str(state.resolve())
    for name, p in config["projects"].items():
        validate_project_name(name)
        validate_profile(p)
    return config


def pause_monitor(config, state):
    private_json(state / "paused", {"at": time.time()})
    lock = Path(config.get("lock_file", "/tmp/ios-automation.xcodebuild.lock"))
    deadline = time.monotonic() + 180
    sources = [str(Path(__file__).resolve())]
    launcher = Path.home() / ".local/bin/agent-qa"
    if launcher.is_symlink() and launcher.resolve() == Path(__file__).resolve(): sources.append(str(launcher))
    while True:
        try: owner = lock.read_text().strip()
        except OSError: return {"automatic_boot_login": "paused"}
        if not owner.isdigit(): return {"automatic_boot_login": "paused"}
        proc = subprocess.run(["/bin/ps", "-p", owner, "-o", "command="], capture_output=True, text=True)
        if proc.returncode or not any(source in proc.stdout for source in sources) or not re.search(r"\bwatch(?:\s|$)", proc.stdout):
            return {"automatic_boot_login": "paused"}
        if time.monotonic() >= deadline:
            raise QAError("future automatic login is paused; the admitted UI operation is still finishing")
        time.sleep(0.3)


def config_digest(config):
    return hashlib.sha256(json.dumps(config, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def gui_request(config, config_path, action, project, screen=None):
    state = Path(config.get("state_dir", Path.home() / ".local/state/agent-qa"))
    request_id = str(uuid.uuid4())
    path = state / "requests" / (request_id + ".json")
    result_path = state / "results" / (request_id + ".json")
    intent = state / "intents" / path.name
    private_json(intent, {"id": request_id, "action": action, "project": project, "screen": screen, "created_at": time.time(), "config_digest": config_digest(config)})
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.replace(intent, path)
    try:
        command(["launchctl", "kickstart", "gui/%s/com.agent-kit.product-qa-requests" % os.getuid()])
        end = time.monotonic() + 300
        while not result_path.exists():
            if time.monotonic() >= end:
                raise QAError("GUI test job has not finished; inspect its receipt before retrying")
            time.sleep(0.5)
        result = json.loads(result_path.read_text())
        result_path.unlink()
        if not result.get("ok"): raise QAError(result.get("error", "GUI test job failed"))
        return result["result"]
    except QAError:
        # Do not remove an admitted request: it may already be running.
        raise


def serve_requests(config):
    state = Path(config.get("state_dir", Path.home() / ".local/state/agent-qa"))
    queue = state / "requests"
    def reject(path):
        target = state / "rejected"
        target.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.replace(path, target / path.name)
    for path in sorted(queue.iterdir() if queue.exists() else []):
        if not path.name.endswith(".json"):
            reject(path)
            continue
        if path.is_symlink() or path.stat().st_uid != os.getuid() or path.stat().st_mode & 0o077:
            reject(path)
            continue
        try:
            item = json.loads(path.read_text())
        except (OSError, ValueError):
            reject(path)
            continue
        if not isinstance(item, dict) or not isinstance(item.get("id"), str) or not re.fullmatch(r"[0-9a-f-]{36}", item["id"]) or path.stem != item["id"]:
            reject(path)
            continue
        completed = state / "completed" / path.name
        if completed.exists():
            if not (state / "results" / path.name).exists(): private_json(state / "results" / path.name, json.loads(completed.read_text()))
            path.unlink()
            continue
        admitted = state / "admitted" / path.name
        try:
            if admitted.exists(): raise QAError("GUI request was interrupted; inspect native state before opening again")
            if item.get("config_digest") != config_digest(config): raise QAError("GUI worker configuration differs from the client request")
            if time.time() - item.get("created_at", 0) > 300: raise QAError("GUI test request expired")
            project = item["project"]
            if project not in config["projects"]: raise QAError("unknown registered project")
            private_json(admitted, {"at": time.time()})
            if item["action"] == "open": result = open_project(config, project, item.get("screen"))
            elif item["action"] == "check":
                p = config["projects"][project]
                result = {"project": project, **check_credentials(p, keychain_password(p))}
            else: raise QAError("unsupported GUI test request")
            response = {"ok": True, "result": result}
        except QAError as exc:
            response = {"ok": False, "error": str(exc)}
        except Exception:
            response = {"ok": False, "error": "GUI test job failed; no sensitive tool output was retained"}
        private_json(completed, response)
        private_json(state / "results" / path.name, response)
        path.unlink()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", default=os.environ.get("AGENT_QA_CONFIG", str(Path.home() / ".config/agent-qa/projects.json")))
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("doctor")
    for name in ("open", "check"):
        sub = commands.add_parser(name)
        sub.add_argument("project")
        if name == "open": sub.add_argument("--screen")
    prep = commands.add_parser("prepare")
    prep.add_argument("project")
    prep.add_argument("--app", required=True)
    prep.add_argument("--reviewed-origin", required=True)
    build = commands.add_parser("build")
    build.add_argument("project")
    build.add_argument("--reviewed-origin", required=True)
    internal = commands.add_parser("native-build", help=argparse.SUPPRESS)
    internal.add_argument("project")
    internal.add_argument("--artifact", required=True)
    commands.add_parser("watch").add_argument("--once", action="store_true")
    commands.add_parser("serve")
    for name in ("pause", "resume", "status"): commands.add_parser(name)
    commands.add_parser("close")
    args = parser.parse_args(argv)
    try:
        config = load_config(args.config)
        state = Path(config.get("state_dir", Path.home() / ".local/state/agent-qa"))
        if args.command == "doctor":
            missing = [tool for tool in ("xcrun", "security", config.get("axe", "axe")) if not shutil.which(tool)]
            if missing: raise QAError("missing tools: " + ", ".join(missing))
            result = {"status": "configured", "projects": list(config["projects"]), "paused": (state / "paused").exists()}
        elif args.command == "prepare":
            result = prepare_build(config, args.config, args.project, args.app, args.reviewed_origin)
        elif args.command == "build":
            result = build_project(config, args.config, args.project, args.reviewed_origin)
        elif args.command == "native-build":
            return perform_native_build(config, args.project, args.artifact)
        elif args.command == "close":
            result = close_devices(config)
        elif args.command in ("open", "check") and config.get("gui_bridge") and os.environ.get("SSH_CONNECTION"):
            result = gui_request(config, args.config, args.command, args.project, getattr(args, "screen", None))
        elif args.command == "serve":
            serve_requests(config)
            return 0
        elif args.command == "check":
            p = config["projects"][args.project]
            result = {"project": args.project, **check_credentials(p, keychain_password(p))}
        elif args.command == "open": result = open_project(config, args.project, args.screen)
        elif args.command == "watch":
            result = watch_once(config)
            if not result: return 0
        elif args.command == "pause":
            result = pause_monitor(config, state)
        elif args.command == "resume":
            (state / "paused").unlink(missing_ok=True)
            result = {"automatic_boot_login": "enabled"}
        else:
            result = {"paused": (state / "paused").exists(), "receipts": {p.stem: json.loads(p.read_text()) for p in state.glob("*.json") if p.stem in config["projects"] or p.stem == "watch-error"}}
        print(json.dumps(result, ensure_ascii=False))
        return 0
    except (QAError, KeyError) as exc:
        message = str(exc) if isinstance(exc, QAError) else "unknown project or incomplete UI configuration"
        print(json.dumps({"status": "failed", "error": message}), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
