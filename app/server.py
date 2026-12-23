# Site Publisher - the app
# Starts a small private web server on this computer and opens the app in your browser.
# Nothing here is reachable from other computers: it only listens on 127.0.0.1.
# Standard library only. Needs Git and the GitHub CLI (gh), which the old script already installed.

import filecmp
import hashlib
import hmac
import io
import json
import mimetypes
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import traceback
import urllib.request
import webbrowser
import zipfile
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, unquote, urlparse

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import engine  # noqa: E402
import lock  # noqa: E402

WIN = os.name == "nt"
PORT = int(os.environ.get("SP_PORT", "47821"))
FAKE = os.environ.get("SP_FAKE_REMOTE", "")          # tests only: a folder of bare repos instead of GitHub
if os.environ.get("SP_DATA"):
    DATA = os.environ["SP_DATA"]
elif WIN:
    DATA = os.path.join(os.environ.get("LOCALAPPDATA") or os.path.expanduser("~"), "SitePublisher")
else:
    DATA = os.path.join(os.path.expanduser("~"), ".sitepublisher")
if os.environ.get("SP_EXCHANGE"):
    EXCHANGE = os.environ["SP_EXCHANGE"]
else:
    _docs = os.path.join(os.path.expanduser("~"), "Documents")
    EXCHANGE = os.path.join(_docs if os.path.isdir(_docs) else os.path.expanduser("~"), "Site Publisher", "For Claude")
INSTR_DIR = os.path.join(os.path.dirname(HERE), "instructions")
BACKUPS = os.path.join(os.path.dirname(EXCHANGE), "Deleted websites")   # Documents\Site Publisher\Deleted websites
NO_WINDOW = 0x08000000 if WIN else 0
NEW_CONSOLE = 0x00000010 if WIN else 0
RAW_REF = "refs/site-publisher/github"      # GitHub's main branch exactly as it is (sealed or plain)
NEED_PASSWORD = "needs-password"            # _fetch_source: the files on GitHub are locked with an unknown password
NEED_PASSWORD_TEXT = ("This site's files on GitHub are locked with its password, and this computer does not "
                      "know it yet. Press Password and type it.")


class Problem(Exception):
    """An error with a message meant for the person using the app."""


class Exists(Problem):
    """A file with that name is already there (the app answers 409, so the page can ask what to do)."""


def _mb(n):
    return ("%.1f MB" % (n / 1048576.0)) if n >= 1048576 else ("%d KB" % max(1, round(n / 1024.0)))


def run(cmd, cwd=None, timeout=600, check=False):
    try:
        p = subprocess.run(cmd, cwd=cwd, capture_output=True, timeout=timeout, creationflags=NO_WINDOW,
                           env=dict(os.environ, GIT_TERMINAL_PROMPT="0", GH_PROMPT_DISABLED="1"))
    except FileNotFoundError:
        raise Problem("'%s' is not installed." % cmd[0])
    except subprocess.TimeoutExpired:
        raise Problem("'%s' took too long and was stopped. Check your internet connection and try again." % cmd[0])
    out = p.stdout.decode("utf-8", "replace").strip()
    err = p.stderr.decode("utf-8", "replace").strip()
    if check and p.returncode != 0:
        raise Problem((err or out or "%s failed" % cmd[0]).splitlines()[-1])
    return p.returncode, out, err


def rmtree(path):
    """Delete a folder, including Git's read-only files on Windows."""
    def fix(func, p, _exc):
        try:
            os.chmod(p, 0o700)
            func(p)
        except OSError:
            pass
    shutil.rmtree(path, onerror=fix)


def refresh_path():
    """Pick up programs installed after the app started (Windows only)."""
    if not WIN:
        return
    try:
        import winreg
        parts = []
        for hive, key in ((winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment"),
                          (winreg.HKEY_CURRENT_USER, "Environment")):
            try:
                with winreg.OpenKey(hive, key) as k:
                    parts.append(winreg.ExpandEnvironmentStrings(winreg.QueryValueEx(k, "Path")[0]))
            except OSError:
                pass
        if parts:
            os.environ["PATH"] = ";".join(parts)
    except Exception:
        pass


# ----------------------------------------------------------------------------
# GitHub
# ----------------------------------------------------------------------------

class Hub:
    def __init__(self):
        self.login = ""
        self.user_id = ""
        self.site_names = None
        self.served = {}         # repo -> settings of the copy GitHub shows (password on and/or images off)
        self.signed_out = False  # tests only: the fake GitHub account was signed out
        self.no_delete = bool(FAKE and os.environ.get("SP_FAKE_NODELETE"))   # tests only: no permission to delete yet

    def tools(self):
        return {"git": bool(shutil.which("git")), "gh": bool(FAKE) or bool(shutil.which("gh"))}

    def sign_in_state(self, force=False):
        if FAKE:
            if self.signed_out:
                self.login = ""
                return False
            self.login = "tester"
            return True
        if self.login and not force:
            return True
        if not shutil.which("gh"):
            return False
        code, out, _ = run(["gh", "api", "user", "--jq", ".login, .id"], timeout=30)
        if code != 0 or not out:
            self.login = ""
            return False
        lines = out.splitlines()
        self.login = lines[0].strip()
        self.user_id = lines[1].strip() if len(lines) > 1 else ""
        run(["gh", "auth", "setup-git"], timeout=30)
        return True

    def sites(self, force=False):
        if self.site_names is not None and not force:
            return self.site_names
        if FAKE:
            self.site_names = sorted(n[:-4] for n in os.listdir(FAKE) if n.endswith(".git"))
            return self.site_names
        code, out, err = run(["gh", "api", "user/repos?affiliation=owner&per_page=100&sort=pushed", "--paginate",
                              "--jq", ".[] | select(.has_pages) | .name"], timeout=60)
        if code != 0:
            raise Problem("Could not get your list of websites from GitHub: %s" % (err.splitlines()[-1] if err else "no answer"))
        self.site_names = [x.strip() for x in out.splitlines() if x.strip()]
        return self.site_names

    def remote(self, repo):
        if FAKE:
            return os.path.join(FAKE, repo + ".git")
        return "https://github.com/%s/%s.git" % (self.login, repo)

    def default_url(self, repo):
        return "https://%s.github.io/%s/" % (self.login.lower(), repo)

    def pages(self, repo):
        """(url, branch). Raises Problem for sites this app must not touch."""
        if FAKE:
            self.served.pop(repo, None)
            if self._fake_source(repo) == lock.BRANCH:
                cfg = self.served_config(repo)
                self.served[repo] = cfg
                return self.default_url(repo), cfg.get("sourceBranch") or "main"
            return self.default_url(repo), None
        code, out, _ = run(["gh", "api", "repos/%s/%s/pages" % (self.login, repo), "--jq",
                            ".build_type, .source.branch, .source.path, .html_url"], timeout=30)
        if code != 0:
            return self.default_url(repo), None
        v = [x.strip() for x in out.splitlines()] + ["", "", "", ""]
        if v[0] == "workflow":
            raise Problem("%s is built by a GitHub Actions workflow, so this app can't safely edit it." % repo)
        if v[2] and v[2] not in ("null", "/"):
            raise Problem("%s publishes from its '%s' folder, so this app can't safely edit it." % (repo, v[2]))
        url = v[3] if v[3].startswith("http") else self.default_url(repo)
        branch = v[1] if v[1] and v[1] != "null" else None
        self.served.pop(repo, None)
        if branch == lock.BRANCH:
            # Password on or images off: GitHub serves the made copy, the real files are on the branch it names.
            cfg = self.served_config(repo)
            self.served[repo] = cfg
            branch = cfg.get("sourceBranch") or "main"
        return (url if url.endswith("/") else url + "/"), branch

    # --- password lock ------------------------------------------------------------
    def _fake_source(self, repo):
        try:
            with open(os.path.join(FAKE, repo + ".pages.json"), encoding="utf-8") as f:
                return json.load(f).get("branch")
        except Exception:
            return None

    def served_config(self, repo):
        """The settings kept on the served copy's branch, or {"missing": True} if they can't be read."""
        if FAKE:
            code, out, _ = run(["git", "--git-dir", self.remote(repo), "show", "%s:%s" % (lock.BRANCH, lock.CONFIG)])
        else:
            code, out, _ = run(["gh", "api", "-H", "Accept: application/vnd.github.raw",
                                "repos/%s/%s/contents/%s?ref=%s" % (self.login, repo, lock.CONFIG, lock.BRANCH)], timeout=30)
        try:
            cfg = json.loads(out) if code == 0 else {}
        except ValueError:
            cfg = {}
        return cfg if isinstance(cfg, dict) and (cfg.get("salt") or "images" in cfg) else {"missing": True}

    def set_source(self, repo, branch):
        """Point GitHub Pages at a branch (the locked copy, or back to the normal files)."""
        if FAKE:
            with open(os.path.join(FAKE, repo + ".pages.json"), "w", encoding="utf-8") as f:
                json.dump({"branch": branch}, f)
            return
        manual = ("Open https://github.com/%s/%s/settings/pages, set Branch to '%s' and the folder to / (root), "
                  "press Save, then come back and press Quick fix." % (self.login, repo, branch))
        # The change is sent as a JSON body: some versions of the GitHub CLI do not nest "source[branch]"
        # fields, and GitHub then answers OK without changing anything.
        os.makedirs(os.path.join(DATA, "tmp"), exist_ok=True)
        fd, body = tempfile.mkstemp(suffix=".json", dir=os.path.join(DATA, "tmp"))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump({"source": {"branch": branch, "path": "/"}}, f)
            code, _, err = run(["gh", "api", "-X", "PUT", "repos/%s/%s/pages" % (self.login, repo), "--input", body], timeout=30)
        finally:
            try:
                os.remove(body)
            except OSError:
                pass
        if code != 0:
            raise Problem("GitHub did not switch the site to the '%s' branch (%s). %s"
                          % (branch, err.splitlines()[-1] if err else "no answer", manual))
        # Make sure GitHub really took it, instead of trusting the OK.
        now = ""
        for _ in range(6):
            _, out, _ = run(["gh", "api", "repos/%s/%s/pages" % (self.login, repo), "--jq", ".source.branch"], timeout=30)
            now = out.strip()
            if now == branch:
                break
            time.sleep(2)
        if now != branch:
            raise Problem("GitHub said yes but is still showing the '%s' branch. %s" % (now or "old", manual))
        run(["gh", "api", "-X", "POST", "repos/%s/%s/pages/builds" % (self.login, repo)], timeout=30)

    def set_default_branch(self, repo, branch):
        """The branch github.com opens on, and the one "Download ZIP" gives. Returns True if it worked."""
        if FAKE:
            code, _, _ = run(["git", "--git-dir", self.remote(repo), "symbolic-ref", "HEAD", "refs/heads/" + branch])
            return code == 0
        code, out, _ = run(["gh", "api", "repos/%s/%s" % (self.login, repo), "--jq", ".default_branch"], timeout=30)
        if code == 0 and out.strip() == branch:
            return True
        code, _, _ = run(["gh", "api", "-X", "PATCH", "repos/%s/%s" % (self.login, repo), "-f", "default_branch=" + branch],
                         timeout=30)
        return code == 0

    def visibility(self, repo):
        if FAKE:
            return os.environ.get("SP_FAKE_VISIBILITY", "public")
        code, out, _ = run(["gh", "api", "repos/%s/%s" % (self.login, repo), "--jq", ".visibility"], timeout=30)
        return out.strip() if code == 0 else ""

    def ensure_pages(self, repo, branch):
        if FAKE:
            return
        code, _, _ = run(["gh", "api", "repos/%s/%s/pages" % (self.login, repo)], timeout=30)
        if code != 0:
            code, _, _ = run(["gh", "api", "-X", "POST", "repos/%s/%s/pages" % (self.login, repo),
                              "-f", "source[branch]=%s" % branch, "-f", "source[path]=/"], timeout=30)
            if code != 0:
                raise Problem("The files are on GitHub, but Pages did not turn on. Turn it on at "
                              "https://github.com/%s/%s/settings/pages (Branch: %s, folder: / root)." % (self.login, repo, branch))

    def build_state(self, repo, sha):
        if FAKE:
            return "built"
        code, out, _ = run(["gh", "api", "repos/%s/%s/pages/builds/latest" % (self.login, repo),
                            "--jq", ".status, .commit"], timeout=30)
        v = [x.strip() for x in out.splitlines()]
        if code == 0 and len(v) >= 2 and v[1] == sha:
            return v[0]
        return "waiting"

    def latest_build(self, repo):
        """(status, commit, error text) of the newest GitHub Pages build."""
        if FAKE:
            _, sha, _ = run(["git", "--git-dir", self.remote(repo), "rev-parse", "HEAD"])
            return os.environ.get("SP_FAKE_BUILD", "built"), sha.strip(), ""
        code, out, _ = run(["gh", "api", "repos/%s/%s/pages/builds/latest" % (self.login, repo),
                            "--jq", ".status, .commit, (.error.message // \"\")"], timeout=30)
        v = [x.strip() for x in out.splitlines()] + ["", "", ""]
        return (v[0], v[1], v[2]) if code == 0 else ("unknown", "", "")

    def request_build(self, repo):
        if FAKE:
            return
        run(["gh", "api", "-X", "POST", "repos/%s/%s/pages/builds" % (self.login, repo)], timeout=30, check=True)

    def live(self, url, head=False):
        """Fetch a file from the live site, going around saved copies. Returns bytes, a size, or None."""
        req = urllib.request.Request(url + ("&" if "?" in url else "?") + "qf=%d" % time.time(),
                                     method="HEAD" if head else "GET",
                                     headers={"Accept-Encoding": "identity", "Cache-Control": "no-cache",
                                              "User-Agent": "SitePublisher"})
        try:
            with urllib.request.urlopen(req, timeout=12) as r:
                if head:
                    n = r.headers.get("Content-Length")
                    return int(n) if n and n.isdigit() else -1
                return r.read()
        except Exception:
            return None

    def create_repo(self, repo, title):
        if FAKE:
            run(["git", "init", "--bare", "-q", "-b", "main", self.remote(repo)], check=True)
            return
        run(["gh", "repo", "create", "%s/%s" % (self.login, repo), "--public", "--description",
             title.replace('"', "") + " - published with Site Publisher"], timeout=60, check=True)

    def can_delete(self):
        """True if the GitHub sign-in may delete repositories, False if it may not, None if GitHub doesn't say."""
        if FAKE:
            return not getattr(self, "no_delete", False)
        code, out, _ = run(["gh", "api", "-i", "user"], timeout=30)
        if code != 0:
            return None
        for line in out.splitlines():
            if line.lower().startswith("x-oauth-scopes:"):
                return "delete_repo" in [x.strip() for x in line.split(":", 1)[1].split(",")]
            if not line.strip():
                break
        return None             # a token without classic scopes: just try

    def delete_repo(self, repo):
        if FAKE:
            if getattr(self, "no_delete", False):
                raise Problem("NEEDS_DELETE_SCOPE")
            rmtree(self.remote(repo))
            cfg = self.remote(repo)[:-4] + ".pages.json"
            if os.path.isfile(cfg):
                os.remove(cfg)
            return
        name = "%s/%s" % (self.login, repo)
        code, out, err = run(["gh", "repo", "delete", name, "--yes"], timeout=120)
        if code != 0 and "unknown flag" in (err + out):            # older GitHub CLI
            code, out, err = run(["gh", "repo", "delete", name, "--confirm"], timeout=120)
        if code != 0:
            msg = (err or out).strip()
            if "delete_repo" in msg or "admin rights" in msg.lower() or "403" in msg:
                raise Problem("NEEDS_DELETE_SCOPE")
            raise Problem("GitHub did not delete %s: %s" % (repo, msg.splitlines()[-1] if msg else "no answer"))

    def exists(self, repo):
        if FAKE:
            return os.path.isdir(self.remote(repo))
        code, _, _ = run(["gh", "repo", "view", "%s/%s" % (self.login, repo), "--json", "name"], timeout=30)
        return code == 0


# ----------------------------------------------------------------------------
# The open site
# ----------------------------------------------------------------------------

class App:
    def __init__(self):
        self.hub = Hub()
        self.lock = threading.RLock()
        self.repo = ""
        self.dir = ""
        self.branch = "main"
        self.url = ""
        self.site = None
        self.is_new = False
        self.notes = []            # messages for the activity list
        self.results = []          # what the last drop did
        self.job = {"running": False, "steps": [], "done": False, "error": "", "url": ""}
        self.batches = {}
        self.held_index = {}       # index pages that were left out, in case the user wants them
        self.review = None         # a change being looked at before it is kept: {"tree", "items", "source"}
        self.exports = {}          # light copies handed to Claude: rel -> {"id", "file", "name", "path", "sig"}
        self.locked = None         # lock settings when the open site has a password
        self.images_off = False    # the live site is shown without its photos
        self.removed = 0           # photos taken out by the last made copy
        self.lock_known = False    # this computer knows that password
        self.source = {}           # GitHub's main branch at the last fetch: {"sealed", "raw", "check", "head"}
        self.waiting = False       # the files are locked on GitHub and this computer has none yet: needs the password
        self.visibility = ""
        self.load_settings()

    # --- settings ----------------------------------------------------------------
    def load_settings(self):
        self.settings = {}
        try:
            with open(os.path.join(DATA, "settings.json"), encoding="utf-8") as f:
                self.settings = json.load(f)
        except Exception:
            pass

    def save_settings(self):
        os.makedirs(DATA, exist_ok=True)
        with open(os.path.join(DATA, "settings.json"), "w", encoding="utf-8") as f:
            json.dump(self.settings, f, indent=2)

    def git(self, *args, check=True, timeout=600):
        return run(["git", "-C", self.dir] + list(args), check=check, timeout=timeout)

    def say(self, text, kind="info"):
        self.notes.append({"t": time.strftime("%H:%M"), "text": text, "kind": kind})
        self.notes = self.notes[-40:]

    # --- open / close --------------------------------------------------------------
    def open(self, repo):
        with self.lock:
            if not self.hub.sign_in_state():
                raise Problem("You are not signed in to GitHub yet.")
            url, branch = self.hub.pages(repo)
            served = self.hub.served.get(repo)
            has_password = bool(served and (served.get("salt") or served.get("missing")))
            d = os.path.join(DATA, "sites", self.hub.login, repo)
            if not os.path.isdir(os.path.join(d, ".git")):
                if os.path.isdir(d):
                    rmtree(d)
                os.makedirs(os.path.dirname(d), exist_ok=True)
                if has_password:
                    # GitHub only has the files locked: start with an empty copy and open them below.
                    run(["git", "init", "-q", "-b", branch or "main", d], check=True)
                    run(["git", "-C", d, "config", "core.longpaths", "true"])
                    run(["git", "-C", d, "remote", "add", "origin", self.hub.remote(repo)], check=True)
                else:
                    cmd = ["git", "clone", "--quiet", "--depth", "30", "-c", "core.longpaths=true"]
                    if branch:
                        cmd += ["--branch", branch]
                    code, out, err = run(cmd + [self.hub.remote(repo), d], timeout=900)
                    if code != 0:
                        rmtree(d)
                        raise Problem("Could not download %s from GitHub: %s" % (repo, (err or out).splitlines()[-1] if (err or out) else ""))
                fresh = True
            else:
                fresh = False
            self.repo, self.dir, self.url, self.is_new = repo, d, url, False
            self.git("config", "core.autocrlf", "false")
            self.git("config", "core.quotepath", "false")
            _, cur, _ = self.git("branch", "--show-current", check=False)
            self.branch = branch or cur or "main"
            self._take_served(served)
            self.source, self.waiting = {}, False
            if has_password or not fresh:
                err = self._fetch_source()
                has_files = self._has_commit()
                if err == NEED_PASSWORD:
                    if not has_files:
                        self.waiting = True
                        self.say("This site has a password, and its files on GitHub are locked with it. Press Password "
                                 "and type it to download them.", "warn")
                    else:
                        self.say(NEED_PASSWORD_TEXT + " Until then you are working from the copy on this computer.", "warn")
                elif err:
                    if not has_files:
                        rmtree(d)
                        raise Problem("Could not download %s from GitHub: %s" % (repo, err))
                    self.say("Could not check GitHub for newer files (%s). Working from the copy on this computer." % err, "warn")
                elif not has_files:
                    self.git("checkout", "-q", "-f", "--no-track", "-B", self.branch, "origin/" + self.branch)
                elif not self.pending():
                    self.git("reset", "--quiet", "--hard", "origin/" + self.branch, check=False)
                else:
                    self.say("You have changes from last time that were not published yet. They are still here.", "warn")
            self._identity()
            self.visibility = self.hub.visibility(repo)
            self.lock_known = self._check_saved_password()
            if self.locked and self.lock_known and self.source and not self.source.get("sealed"):
                self.say("Your original pages on GitHub can still be downloaded without the password. Press Publish "
                         "once to lock them too.", "warn")
            self.site = engine.Site(d, repo)
            self.site.url = self.site.url or url
            self.results = []
            self.review = None
            self.load_exports()
            self.settings["last"] = repo
            self.save_settings()

    def _has_commit(self):
        code, _, _ = self.git("rev-parse", "--verify", "--quiet", "HEAD", check=False)
        return code == 0

    def _identity(self):
        code, out, _ = self.git("config", "user.email", check=False)
        if not out:
            login = self.hub.login or "site-publisher"
            mail = ("%s+%s@users.noreply.github.com" % (self.hub.user_id, login)) if self.hub.user_id else login + "@users.noreply.github.com"
            self.git("config", "user.email", mail)
            self.git("config", "user.name", login)

    def new_site(self, title):
        with self.lock:
            title = title.strip()
            if not title:
                raise Problem("Give the website a name.")
            repo = engine.slugify(title)
            if self.hub.exists(repo):
                raise Problem("You already have a GitHub repository called '%s'. Pick another name, or open that site." % repo)
            d = os.path.join(DATA, "sites", self.hub.login, repo)
            if os.path.isdir(d):
                rmtree(d)
            os.makedirs(d)
            run(["git", "init", "-q", "-b", "main", d], check=True)
            run(["git", "-C", d, "config", "core.longpaths", "true"])
            self.repo, self.dir, self.branch, self.is_new = repo, d, "main", True
            self.locked, self.lock_known, self.visibility, self.images_off = None, False, "public", False
            self.source, self.waiting = {}, False
            self.url = self.hub.default_url(repo)
            self.git("config", "core.autocrlf", "false")
            self.git("config", "core.quotepath", "false")
            self._identity()
            self.site = engine.Site(d, repo)
            self.site.title = title
            self.site.url = self.url
            self.site.create_index()
            self.site.build(self.url)
            self.results = []
            self.review = None
            self.exports = {}
            self.say("Started a new website called '%s'. Drop pages in, then press Publish." % title)

    # --- state -----------------------------------------------------------------------
    def pending(self):
        code, out, _ = self.git("status", "--porcelain=v1", "-z", check=False)
        items = []
        parts = out.split("\0") if out else []
        i = 0
        while i < len(parts):
            p = parts[i]
            if len(p) > 3:
                st, path = p[:2], p[3:]
                if st[0] in "RC":
                    i += 1
                items.append((st, path))
            i += 1
        return items

    def can_undo(self):
        if not self.site or self.is_new:
            return ""
        code, out, _ = self.git("log", "-1", "--format=%s%n%cr", check=False)
        lines = out.splitlines()
        has_parent, _, _ = self.git("rev-parse", "--verify", "--quiet", "HEAD~1", check=False)
        if self.locked and not self.source.get("sealed"):
            return ""     # the first publish with a password restarts the history on GitHub
        if code == 0 and has_parent == 0 and lines and lines[0].startswith("Site Publisher:") and not self.pending():
            return "%s (%s)" % (lines[0][len("Site Publisher:"):].strip(), lines[1] if len(lines) > 1 else "")
        return ""

    def state(self):
        hub = self.hub
        tools = hub.tools()
        out = {"version": engine.VERSION, "tools": tools, "signedIn": False, "account": "", "sites": [],
               "site": None, "notes": self.notes, "results": self.results, "job": self.job, "fake": bool(FAKE),
               "previewPort": PORT + 1, "last": self.settings.get("last", "")}
        if not (tools["git"] and tools["gh"]):
            return out
        try:
            out["signedIn"] = hub.sign_in_state()
        except Problem:
            out["signedIn"] = False
        if not out["signedIn"]:
            return out
        out["account"] = hub.login
        try:
            out["sites"] = hub.sites()
        except Problem as e:
            out["sitesError"] = str(e)
        if self.site:
            with self.lock:
                s = self.site
                pend = self.pending()
                status = {}
                for st, path in pend:
                    status[path.lower()] = "new" if ("?" in st or "A" in st) else ("gone" if "D" in st else "changed")
                ix = s.index_tab()
                cards = s.cards() if ix else {}
                tabs = []
                for t in s.tabs:
                    c = cards.get(os.path.basename(t["file"]).lower())
                    tabs.append({"file": t["file"], "label": t["label"], "isIndex": t is ix,
                                 "status": status.get(t["file"].lower(), ""),
                                 "kept": t["file"] in s.kept,
                                 "card": c.fields() if c is not None else None})
                real = [p for p in pend if p[1] not in ("README.md",)]
                out["site"] = {"repo": self.repo, "url": self.url, "title": s.title, "zoom": s.zoom,
                               "layout": s.layout, "hasIndex": bool(ix), "indexFile": ix["file"] if ix else "",
                               "tabs": tabs, "pending": len(real), "isNew": self.is_new,
                               "pendingList": [{"state": st.strip(), "path": p} for st, p in real][:60],
                               "issues": s.health(), "canUndo": self.can_undo(),
                               "review": ({"tree": self.review["tree"], "items": self.review["items"],
                                           "source": self.review["source"], "canRedo": bool(self.review.get("redo"))}
                                          if self.review else None),
                               "withClaude": sorted(self.exports), "claudeReady": self.claude_ready(),
                               "inbox": [os.path.basename(p) for p, _ in self.inbox_ready()],
                               "mdInbox": [os.path.basename(p) for p, _ in self.md_ready()],
                               "repoUrl": "" if FAKE else "https://github.com/%s/%s" % (hub.login, self.repo),
                               "lock": self.lock_info(), "images": self.images_info()}
        return out

    # --- changes -----------------------------------------------------------------------
    def changed(self):
        """Call after any change: rebuild what is worked out from the pages."""
        s = self.site
        s.notes = []
        s.build(self.url)
        for n in s.notes:
            self.say(n)

    def need(self, files=True):
        if not self.site:
            raise Problem("Choose a website first.")
        if files and self.waiting:
            raise Problem("This site has a password. Press Password and type it, so its pages can be downloaded first.")

    # --- look before you keep ---------------------------------------------------------
    def checkpoint(self):
        """Remember exactly how the site is now, so a change can be cancelled."""
        self.git("add", "-A")
        _, tree, _ = self.git("write-tree")
        return tree.strip()

    def keep_review(self):
        with self.lock:
            if self.review:
                self.say("Kept the change. It goes live when you publish.", "good")
            self.review = None

    def cancel_review(self):
        with self.lock:
            if not self.review:
                return
            self.git("add", "-A")
            self.git("read-tree", "--reset", "-u", self.review["tree"])
            self.site = engine.Site(self.dir, self.repo)
            self.site.url = self.site.url or self.url
            self.review = None
            self.results = [r for r in self.results if not r.get("reviewing")]
            self.say("Cancelled. Everything is back the way it was.")

    def _from_copy(self, name, data, target):
        """If this file is a light copy (it has markers), put the photos and math back.

        Returns (data, target, warnings).
        """
        try:
            text = data.decode("utf-8-sig")
        except UnicodeDecodeError:
            return data, target, []
        ident, rest = engine.read_copy(text)
        meta = None
        if ident:
            for m in self.exports.values():
                if m["id"] == ident:
                    meta = m
        if meta is None and target and target in self.exports and (ident or engine.has_markers(text)):
            meta = self.exports[target]
        if meta is None and not (ident or (target and engine.has_markers(text))):
            return data, target, []
        warnings = []
        table = None
        if meta is not None:
            try:
                with open(meta["table"], encoding="utf-8") as f:
                    table = json.load(f)
                target = target or (meta["file"] if self.site._tab(meta["file"]) else None)
            except Exception:
                table = None
        if table is None:
            if not target:
                raise Problem("This is a light copy of a page, but the app no longer knows which page it came from. "
                              "Use Replace on the page it belongs to.")
            old, _ = engine.read_text(self.site.path(target))
            _, table = engine.fold_source(old, "all")
            warnings.append("The record of this light copy was missing, so its markers were matched against the page as it is now.")
        full, info = engine.unfold_source(rest, table)
        gone = info["images"] + info["svgs"]
        if gone:
            warnings.append("%d picture%s, drawing%s or formula%s from the old page %s not in the new one."
                            % (gone, *(("", "", "", "is") if gone == 1 else ("s", "s", "s", "are"))))
        if info["unknown"]:
            warnings.append("%d marker%s did not match anything and %s left as plain text. Look for [[ in the page."
                            % (info["unknown"], "" if info["unknown"] == 1 else "s", "was" if info["unknown"] == 1 else "were"))
        if not re.search(r"(?i)</html\s*>", full[-4000:]):
            warnings.append("The file has no </html> at the end. It may have been cut off.")
        return full.encode("utf-8"), target, warnings

    def import_files(self, files, target=None, source="", choices=None):
        """files: list of (relative path, bytes). Adds pages, picks up their pictures, opens zips.

        target: replace exactly this page. Nothing is kept until the review is accepted.
        choices: {dropped name: "new" | page file}: what the person picked on the review screen ("Not right?").
        """
        choices = dict(choices or {})
        self.need()
        with self.lock:
            s = self.site
            tree = self.checkpoint()
            pages, pool, results = [], [], []
            for name, data in files:
                low = name.lower()
                if low.endswith(".zip"):
                    try:
                        zp, skipped = engine.read_zip(data)
                    except Exception:
                        results.append({"name": os.path.basename(name), "action": "error",
                                        "message": "This zip file could not be opened."})
                        continue
                    for n, raw, assets in zp:
                        pages.append((n, raw, assets))
                    if not zp:
                        results.append({"name": os.path.basename(name), "action": "error",
                                        "message": "There are no HTML pages in this zip file."})
                elif re.search(r"\.html?$", low):
                    pages.append((name, data, None))
                else:
                    pool.append((name.replace("\\", "/"), data))
            pool_named = pool + [(os.path.basename(n), d) for n, d in pool]
            if target:
                if s._tab(target) is None:
                    raise Problem("That page is not on the site.")
                real = [p for p in pages if os.path.basename(p[0]).lower() not in ("index.html", "index.htm")] or pages
                if len(real) != 1:
                    raise Problem("Choose one HTML file to replace this page with (you chose %d)." % len(real))
                pages = real

            def order(p):
                k = engine.num_key(os.path.basename(p[0]))
                return (0, k[1]) if k else (1, ())
            for name, data, assets in sorted(pages, key=order):
                base = os.path.dirname(name.replace("\\", "/"))
                extra = list(assets or [])
                for n, d in pool_named:
                    rel = n[len(base) + 1:] if base and n.startswith(base + "/") else n
                    extra.append((rel, d))
                try:
                    data, tgt, copy_warn = self._from_copy(name, data, target)
                    pick = choices.get(name)
                    if pick and pick != "new" and s._tab(pick) is None:
                        pick = None                       # that page is gone: decide again
                    r = s.add_page(data, name, assets=extra, replace=tgt or (pick if pick != "new" else None),
                                   as_new=pick == "new" and not tgt)
                    if pick and not tgt:
                        r["picked"] = pick
                    r["warnings"] = copy_warn + r.get("warnings", [])
                    if tgt:
                        r["replaced"] = True
                except Problem as e:
                    r = {"name": os.path.basename(name), "action": "error", "message": str(e)}
                except Exception as e:
                    r = {"name": os.path.basename(name), "action": "error", "message": "Could not read this page (%s)." % e}
                if r.get("action") == "skipped-index":
                    token = "ix%d" % (len(self.held_index) + 1)
                    self.held_index[token] = (name, data)
                    r["token"] = token
                r["source"] = source
                r["dropped"] = name
                results.append(r)
            if pool and not pages:
                n_ok = 0
                for n, d in pool:
                    if s.add_asset(d, n):
                        n_ok += 1
                results.append({"name": "%d file%s" % (n_ok, "" if n_ok == 1 else "s"), "action": "assets",
                                "message": "Put next to your pages (pictures and other files the pages use)."})
            self.changed()
            # fill in the card that ended up on the index, for the summary
            cards = s.cards()
            _, was, _ = self.git("ls-tree", "-r", "--name-only", "-z", tree, check=False)
            before = set(was.split("\0"))
            for r in results:
                c = cards.get(os.path.basename(r.get("file", "")).lower()) if r.get("file") else None
                if c is not None:
                    r["cardFields"] = c.fields()
                r["hadBefore"] = bool(r.get("file")) and r["file"] in before and not r.get("renamed_from")
                r["reviewing"] = True
            changed = self.checkpoint() != tree
            for r in self.results:
                r.pop("reviewing", None)
            self.results = [r for r in self.results if r.get("action") in ("added", "updated")] + results
            if changed or any(r.get("token") for r in results):
                self.review = {"tree": tree, "items": results, "source": source,
                               "redo": {"files": files, "target": target, "choices": choices}}
            return results

    def redo_review(self, picks):
        """'Not right?' on the review screen: put everything back, then add the same files again with the choices made.
        picks: {dropped name: "new" | page file | "" (let Site Publisher decide)}."""
        with self.lock:
            rv = self.review
            if not rv or not rv.get("redo"):
                raise Problem("There is nothing to change here.")
            redo = rv["redo"]
            choices = dict(redo["choices"])
            for k, v in (picks or {}).items():
                if v:
                    choices[k] = v
                else:
                    choices.pop(k, None)
            self.git("add", "-A")
            self.git("read-tree", "--reset", "-u", rv["tree"])
            self.site = engine.Site(self.dir, self.repo)
            self.site.url = self.site.url or self.url
            self.review = None
            self.results = [r for r in self.results if not r.get("reviewing")]
            res = self.import_files(redo["files"], target=redo["target"], source=rv["source"], choices=choices)
            if not self.review:          # the choices undo the whole change: still show it, so it can be kept or cancelled
                tree = self.checkpoint()
                self.review = {"tree": tree, "items": res, "source": rv["source"],
                               "redo": {"files": redo["files"], "target": redo["target"], "choices": choices}}
            return res

    def use_held_index(self, token, as_page=False):
        self.need()
        with self.lock:
            if token not in self.held_index:
                raise Problem("That file is no longer available. Drop it in again.")
            name, data = self.held_index.pop(token)
            r = self.site.add_page(data, name, as_index=not as_page, as_page=as_page)
            self.changed()
            cards = self.site.cards()
            c = cards.get(os.path.basename(r.get("file", "")).lower()) if r.get("file") else None
            if c is not None:
                r["cardFields"] = c.fields()
            r["reviewing"] = True
            r["hadBefore"] = not as_page
            for holder in ([self.review["items"]] if self.review else []) + [self.results]:
                for i, x in enumerate(holder):
                    if x.get("token") == token:
                        holder[i] = r

    def browse(self):
        """A normal Windows 'Open' window. Also brings the pictures that sit next to each page."""
        code = ("import json,tkinter as tk\nfrom tkinter import filedialog\nr=tk.Tk();r.withdraw();r.attributes('-topmost',True)\n"
                "p=filedialog.askopenfilenames(title='Choose pages to add',filetypes=[('Pages and zip files','*.html *.htm *.zip'),('All files','*.*')])\n"
                "print(json.dumps(list(p)))")
        c, out, err = run([sys.executable, "-c", code], timeout=3600)
        if c != 0:
            raise Problem("nodialog")
        try:
            paths = json.loads(out.splitlines()[-1]) if out else []
        except Exception:
            paths = []
        if not paths:
            return []
        files = []
        for p in paths:
            with open(p, "rb") as f:
                data = f.read()
            files.append((os.path.basename(p), data))
            if re.search(r"(?i)\.html?$", p):
                try:
                    text = data.decode("utf-8-sig", "replace")
                    for ref in engine.read_page(text, p)["assets"]:
                        ap = os.path.normpath(os.path.join(os.path.dirname(p), *ref.split("/")))
                        if os.path.isfile(ap) and os.path.getsize(ap) < 100 * 1024 * 1024:
                            with open(ap, "rb") as f:
                                files.append((ref, f.read()))
                except Exception:
                    pass
        return self.import_files(files)

    # --- publish -------------------------------------------------------------------------
    def describe_changes(self):
        added = [r.get("label") or r["name"] for r in self.results if r["action"] == "added"]
        updated = [r.get("label") or r["name"] for r in self.results if r["action"] == "updated"]
        bits = []
        if added:
            bits.append("add " + ", ".join(added[:3]) + (" and %d more" % (len(added) - 3) if len(added) > 3 else ""))
        if updated:
            bits.append("update " + ", ".join(updated[:3]) + (" and %d more" % (len(updated) - 3) if len(updated) > 3 else ""))
        return "; ".join(bits) or "update site"

    def publish(self):
        self.need()
        if self.job["running"]:
            raise Problem("Already publishing.")
        if self.locked and not self.lock_known:
            raise Problem("This site has a password, but this computer does not know it yet. Press Password "
                          "and type it, so your new pages can be locked too. Then publish.")
        self.job = {"running": True, "steps": [], "done": False, "error": "", "url": self.url, "kind": "publish"}
        threading.Thread(target=self._publish, daemon=True).start()

    def _step(self, text):
        if self.job["steps"]:
            self.job["steps"][-1]["done"] = True
        self.job["steps"].append({"text": text, "done": False})

    def _publish(self):
        job = self.job
        try:
            with self.lock:
                self._step("Updating the index page, tab bar and zoom")
                self.changed()
                self.git("add", "-A")
                code, _, _ = self.git("diff", "--cached", "--quiet", check=False)
                dirty = code != 0
                if dirty:
                    msg = "Site Publisher: " + self.describe_changes()
                    self.git("commit", "-q", "-m", msg)
                if self.is_new:
                    self._step("Creating the website on GitHub")
                    self.hub.create_repo(self.repo, self.site.title)
                    self.git("remote", "add", "origin", self.hub.remote(self.repo), check=False)
                else:
                    err = self._fetch_source()
                    if err == NEED_PASSWORD:
                        raise Problem(NEED_PASSWORD_TEXT)
                    if err and self.locked:
                        raise Problem("Could not reach GitHub: %s" % err)
                    if not err:
                        _, behind, _ = self.git("rev-list", "--count", "HEAD..origin/" + self.branch, check=False)
                        if behind.strip() not in ("", "0"):
                            self._step("Combining with changes made somewhere else")
                            c, out, err = self.git("rebase", "--quiet", "origin/" + self.branch, check=False)
                            if c != 0:
                                self.git("rebase", "--abort", check=False)
                                raise Problem("The site was changed somewhere else in a way that clashes with your "
                                              "changes. Press Discard, then add your pages again.")
                sealing = False
                if self.locked:
                    key, salt = self._current_key()
                    if self._needs_reroot(key):
                        self._reroot()
                        sealing = True
                _, ahead, _ = self.git("rev-list", "--count", "origin/%s..HEAD" % self.branch, check=False)
                need_push = self.is_new or sealing or ahead.strip() not in ("", "0")
                if not need_push:
                    self._step("Nothing new to upload")
                elif self.locked:
                    self._step("Locking your original files on GitHub too" if sealing else "Uploading to GitHub (locked)")
                    self._push_sealed(key, salt)
                else:
                    self._step("Uploading to GitHub")
                    c, out, err = self.git("push", "-q", "-u", "origin", self.branch, check=False, timeout=1200)
                    if c != 0:
                        raise Problem("The upload to GitHub failed: %s" % ((err or out).splitlines()[-1] if (err or out) else "no answer"))
                _, sha, _ = self.git("rev-parse", "HEAD")
                build_sha = sha.strip()
                if self.served_on():
                    self._step("Locking the pages with your password" if self.locked else "Taking the images out of the pages")
                    build_sha, uploaded, _ = self._served_copy("HEAD")
                    need_push = need_push or uploaded
                if self.locked:
                    self._default_branch(lock.BRANCH)
                self.hub.ensure_pages(self.repo, lock.BRANCH if self.served_on() else self.branch)
                if self.is_new:
                    self.url, _ = self.hub.pages(self.repo)
                    self.hub.site_names = None
                if not FAKE:
                    run(["gh", "repo", "edit", "%s/%s" % (self.hub.login, self.repo), "--homepage", self.url], timeout=30)
                self.is_new = False
                self.results = []
            job["url"] = self.url
            if need_push:
                self._wait_build(build_sha)
            self._step("Live" if not job.get("slow") else "Uploaded. GitHub is still building; it should be live within a couple of minutes")
            job["steps"][-1]["done"] = True
            self.say("Published. Your site is live at %s" % self.url, "good")
        except Problem as e:
            job["error"] = str(e)
            self.say(str(e), "bad")
        except Exception as e:
            traceback.print_exc()
            job["error"] = "Something went wrong: %s" % e
        finally:
            job["running"] = False
            job["done"] = True

    def _wait_build(self, sha):
        job = self.job
        self._step("GitHub is building the site (usually under a minute)")
        state = "waiting"
        for _ in range(40):
            state = self.hub.build_state(self.repo, sha)
            if state in ("built", "errored"):
                break
            time.sleep(0 if FAKE else 4)
        if state == "errored":
            raise Problem("GitHub reported a build error. Details: https://github.com/%s/%s/actions" % (self.hub.login, self.repo))
        if state != "built":
            job["slow"] = True

    # --- password lock ------------------------------------------------------------------
    def _lock_key(self):
        return "%s/%s" % (self.hub.login, self.repo)

    def _saved_lock(self):
        return (self.settings.get("locks") or {}).get(self._lock_key()) or {}

    def _check_saved_password(self):
        if not self.locked:
            return False
        pw = self._saved_lock().get("password", "")
        if not pw:
            return False
        if self.locked.get("missing"):
            return True
        return lock.password_fits(pw, self.locked)

    def _remember_password(self, password, salt, details=None):
        old = self._saved_lock()
        entry = {"password": password, "salt": salt, "details": self._details() if details is None else details}
        # The old password is kept until the files on GitHub are locked with the new one, in case that step fails.
        prev = old.get("password") if old.get("password") and old.get("password") != password else old.get("previous")
        if prev and prev != password:
            entry["previous"] = prev
        self.settings.setdefault("locks", {})[self._lock_key()] = entry
        self.save_settings()

    # --- the real files on GitHub, locked -------------------------------------------------
    # With a password on, GitHub's main branch holds the real files only as sealed Git objects (lock.py has the
    # format). Locally nothing changes: the branch has the real files and origin/<branch> is what was published.
    # _fetch_source and _push_sealed stand in for "git fetch" and "git push" of that branch.
    _keys = {}

    @classmethod
    def _derive(cls, password, salt):
        k = (password, salt)
        if k not in cls._keys:
            cls._keys[k] = lock.derive(password, salt)
        return cls._keys[k]

    def _current_key(self):
        saved = self._saved_lock()
        pw = saved.get("password", "")
        salt = (self.locked or {}).get("salt") or saved.get("salt")
        if not pw or not salt:
            raise Problem("This computer does not know the site's password. Press Password and type it.")
        return self._derive(pw, salt), salt

    def _source_key(self, info):
        """The key that opens GitHub's sealed copy, from a password this computer knows, or None."""
        saved = self._saved_lock()
        for pw in (saved.get("password"), saved.get("previous")):
            if pw and info.get("salt") and info.get("check"):
                key = self._derive(pw, info["salt"])
                if hmac.compare_digest(lock.check_value(key), str(info["check"])):
                    return key
        return None

    def _work(self):
        work = os.path.join(DATA, "tmp")
        os.makedirs(work, exist_ok=True)
        return tempfile.mkdtemp(prefix="seal-", dir=work)

    def _objects(self, shas):
        """[(sha, type, raw Git object bytes)] for these objects, read in one go."""
        if not shas:
            return []
        r = subprocess.run(["git", "-C", self.dir, "cat-file", "--batch"], input="".join(s + "\n" for s in shas).encode(),
                           capture_output=True, creationflags=NO_WINDOW, timeout=1800)
        if r.returncode != 0:
            raise Problem("Could not read the site's files: %s" % r.stderr.decode("utf-8", "replace").strip())
        out, pos, res = r.stdout, 0, []
        for sha in shas:
            end = out.index(b"\n", pos)
            head = out[pos:end].split()
            if len(head) != 3:
                raise Problem("A file of the site is missing on this computer (%s). Use Quick fix, Start over." % sha[:10])
            size = int(head[2])
            body = out[end + 1:end + 1 + size]
            res.append((sha, head[1].decode(), head[1] + b" " + head[2] + b"\0" + body))
            pos = end + 1 + size + 1
        return res

    def _missing(self, shas):
        if not shas:
            return set()
        r = subprocess.run(["git", "-C", self.dir, "cat-file", "--batch-check"], input="".join(s + "\n" for s in shas).encode(),
                           capture_output=True, creationflags=NO_WINDOW, timeout=600)
        return {ln.split()[0] for ln in r.stdout.decode("ascii", "replace").splitlines() if ln.endswith(" missing")}

    def _seal_names(self, check):
        """Which sealed files on GitHub this computer has already opened: {path: object id}."""
        try:
            with open(os.path.join(self.dir, ".git", "site-publisher-sealed.json"), encoding="utf-8") as f:
                d = json.load(f)
            return dict(d.get("names") or {}) if d.get("check") == check else {}
        except Exception:
            return {}

    def _save_seal_names(self, check, names):
        try:
            with open(os.path.join(self.dir, ".git", "site-publisher-sealed.json"), "w", encoding="utf-8") as f:
                json.dump({"check": check, "names": names}, f)
        except OSError:
            pass

    def _fetch_source(self, timeout=300):
        """Bring the newest published files from GitHub into origin/<branch>.

        Returns '' when done, NEED_PASSWORD when they are locked with a password this computer does not know,
        or what went wrong."""
        code, _, err = self.git("fetch", "--quiet", "--no-tags", self.hub.remote(self.repo),
                                "+refs/heads/%s:%s" % (self.branch, RAW_REF), check=False, timeout=timeout)
        if code != 0:
            return err.splitlines()[-1] if err else "no answer"
        _, raw, _ = self.git("rev-parse", RAW_REF)
        raw = raw.strip()
        code, info, _ = self.git("show", "%s:%s" % (RAW_REF, lock.SEAL_INFO), check=False)
        if code != 0:
            # plain files, as on a site without a password
            self.git("update-ref", "refs/remotes/origin/" + self.branch, raw)
            self.source = {"sealed": False, "raw": raw}
            return ""
        try:
            info = json.loads(info)
        except ValueError:
            info = {}
        self.source = {"sealed": True, "raw": raw, "check": info.get("check", ""), "head": ""}
        key = self._source_key(info)
        if key is None:
            return NEED_PASSWORD
        head = self._open_sealed(key, info["check"])
        self.git("update-ref", "refs/remotes/origin/" + self.branch, head)
        self.source["head"] = head
        return ""

    def _open_sealed(self, key, check):
        """Turn GitHub's sealed objects back into Git objects here. Returns the published commit."""
        _, listing, _ = self.git("ls-tree", "-r", "-z", RAW_REF, "--", lock.SEAL_OBJ.rstrip("/"), check=False)
        names = self._seal_names(check)
        todo = []
        for row in listing.split("\0"):
            m = re.match(r"\d+ blob ([0-9a-f]{40})\t(.+)$", row)
            if m and m.group(2) not in names:
                todo.append((m.group(2), m.group(1)))
        work = self._work()
        try:
            if todo:
                files = [raw[raw.index(b"\0") + 1:] for _, _, raw in self._objects([b for _, b in todo])]
                try:
                    opened = lock.open_objects(key, files, work)
                except lock.LockError as e:
                    raise Problem(str(e))
                gone = self._missing([sha for sha, _, _ in opened])
                objdir = os.path.join(self.dir, ".git", "objects")
                for (path, _), (sha, _, raw) in zip(todo, opened):
                    if lock.object_path(key, sha) != path:
                        raise Problem("A locked file on GitHub does not belong where it is. Use Quick fix, Start over.")
                    if sha in gone:
                        d = os.path.join(objdir, sha[:2])
                        os.makedirs(d, exist_ok=True)
                        tmp = os.path.join(d, "tmp_" + sha[2:])
                        with open(tmp, "wb") as f:
                            f.write(zlib.compress(raw, 1))
                        os.replace(tmp, os.path.join(d, sha[2:]))
                    names[path] = sha
            _, text, _ = self.git("show", "%s:%s" % (RAW_REF, lock.SEAL_HEAD), check=False)
            try:
                head = lock.open_head(key, text, work)
            except lock.LockError as e:
                raise Problem(str(e))
        finally:
            rmtree(work)
        c, listing, e = self.git("rev-list", "--objects", head, check=False)
        if c != 0 or self._missing(list(dict.fromkeys(ln.split()[0] for ln in listing.splitlines() if ln.strip()))):
            raise Problem("The locked copy on GitHub is incomplete (%s). Publish again from the computer that "
                          "made it." % (e.splitlines()[-1] if e else "missing files"))
        self._save_seal_names(check, names)
        return head

    def _needs_reroot(self, key):
        """True unless GitHub already has this branch sealed with this key."""
        s = self.source
        return not (s.get("sealed") and s.get("head") and s.get("check") == lock.check_value(key))

    def _reroot(self):
        """Start the history again at the current files, so nothing from before can be read on GitHub.
        Only the commit changes: the files and any unpublished changes stay as they are."""
        _, tree, _ = self.git("rev-parse", "HEAD^{tree}")
        _, new, _ = self.git("commit-tree", tree.strip(), "-m",
                             "Site Publisher: locked with a password (versions from before are not kept on GitHub)")
        self.git("update-ref", "HEAD", new.strip())
        return new.strip()

    def _push_sealed(self, key, salt):
        """Upload HEAD to GitHub's main branch as sealed objects (only the new ones, unless the key changed)."""
        _, head, _ = self.git("rev-parse", "HEAD")
        head = head.strip()
        check = lock.check_value(key)
        same = not self._needs_reroot(key)
        parent = self.source["raw"] if same else ""
        _, listing, _ = self.git("rev-list", "--objects", head, *(["^" + self.source["head"]] if same else []))
        shas = list(dict.fromkeys(ln.split()[0] for ln in listing.splitlines() if ln.strip()))
        names = self._seal_names(check) if same else {}
        work = self._work()
        try:
            files = lock.seal_objects(key, [(sha, raw) for sha, _, raw in self._objects(shas)], work)
            for sha in shas:
                names[lock.object_path(key, sha)] = sha
            files[lock.SEAL_HEAD] = lock.seal_head(key, head, work).encode("utf-8")
            files[lock.SEAL_INFO] = lock.seal_info(key, salt).encode("utf-8")
            files["README.md"] = lock.seal_readme(self.site.title, self.url).encode("utf-8")
            env = dict(os.environ, GIT_INDEX_FILE=os.path.join(work, "index"), GIT_TERMINAL_PROMPT="0")

            def g(*args, data=None):
                p = subprocess.run(["git", "-C", self.dir] + list(args), input=data, capture_output=True, env=env,
                                   creationflags=NO_WINDOW, timeout=1800)
                if p.returncode != 0:
                    raise Problem("Could not lock the files for GitHub: %s"
                                  % (p.stderr.decode("utf-8", "replace").strip().splitlines() or ["git failed"])[-1])
                return p.stdout.decode("utf-8", "replace").strip()
            g("read-tree", parent) if parent else g("read-tree", "--empty")
            paths = []
            for i, (path, data) in enumerate(files.items()):
                fp = os.path.join(work, "f%d" % i)
                with open(fp, "wb") as f:
                    f.write(data)
                paths.append((path, fp))
            blobs = g("hash-object", "-w", "--no-filters", "--stdin-paths", data="".join(fp + "\n" for _, fp in paths).encode("utf-8")).split()
            g("update-index", "--add", "--index-info",
              data="".join("100644 %s\t%s\n" % (b, p) for (p, _), b in zip(paths, blobs)).encode("utf-8"))
            tree = g("write-tree")
            commit = g("commit-tree", tree, "-m", "Site Publisher: locked files", *(["-p", parent] if parent else []))
        finally:
            rmtree(work)
        c, out, err = self.git("push", "-q", *([] if parent else ["-f"]), self.hub.remote(self.repo),
                               "%s:refs/heads/%s" % (commit, self.branch), check=False, timeout=1800)
        if c != 0:
            raise Problem("The upload to GitHub failed: %s" % ((err or out).splitlines()[-1] if (err or out) else "no answer"))
        self.git("update-ref", RAW_REF, commit)
        self.git("update-ref", "refs/remotes/origin/" + self.branch, head)
        self._save_seal_names(check, names)
        self.source = {"sealed": True, "raw": commit, "check": check, "head": head}
        saved = self._saved_lock()
        if saved.pop("previous", None):
            self.save_settings()

    def _push_plain(self):
        """Put the published files back on GitHub's main branch readable (the password is going off)."""
        if not self.source.get("sealed"):
            return
        c, out, err = self.git("push", "-q", "-f", self.hub.remote(self.repo),
                               "refs/remotes/origin/%s:refs/heads/%s" % (self.branch, self.branch), check=False, timeout=1800)
        if c != 0:
            raise Problem("The upload to GitHub failed: %s" % ((err or out).splitlines()[-1] if (err or out) else "no answer"))
        _, sha, _ = self.git("rev-parse", "origin/" + self.branch)
        self.git("update-ref", RAW_REF, sha.strip())
        self.source = {"sealed": False, "raw": sha.strip()}

    def _default_branch(self, branch):
        if not self.hub.set_default_branch(self.repo, branch):
            self.say("GitHub did not switch the repository's main view to the '%s' branch. Nothing is readable "
                     "there without the password either way." % branch if branch == lock.BRANCH else
                     "GitHub did not switch the repository's main view back to '%s'." % branch, "warn")

    def _details(self):
        """The Google Docs link shown on the password screen ('' for none)."""
        saved = self._saved_lock()
        if "details" in saved:
            return saved.get("details") or ""
        return (self.locked or {}).get("details") or ""

    def _fetch_locked(self):
        """Bring the locked copy's newest version from GitHub. Returns its commit, or '' if there is none."""
        ref = "refs/remotes/origin/" + lock.BRANCH
        code, _, _ = self.git("fetch", "--quiet", "--depth", "1", "origin", "+refs/heads/%s:%s" % (lock.BRANCH, ref),
                              check=False, timeout=300)
        if code != 0:
            self.git("update-ref", "-d", ref, check=False)
            return ""
        _, sha, _ = self.git("rev-parse", "--verify", "--quiet", ref, check=False)
        return sha.strip()

    def served_on(self):
        """GitHub shows a made copy (password on and/or images off) instead of the normal files."""
        return bool(self.locked or self.images_off)

    def _take_served(self, cfg):
        """Read the served copy's settings: is there a password, are the images off."""
        self.locked = cfg if cfg and (cfg.get("salt") or cfg.get("missing")) else None
        self.images_off = bool(cfg and cfg.get("images") is False)

    def _served_copy(self, ref, password=None, salt=None, details=None, images=None, locked=None):
        """Make the copy GitHub shows from the files of `ref` (photos taken out and/or pages locked), and upload it.
        Returns (commit, uploaded, pages). Same files and same settings: nothing is uploaded."""
        locked = bool(self.locked) if locked is None else locked
        images = (not self.images_off) if images is None else images
        if locked and password is None:
            saved = self._saved_lock()
            password = saved.get("password", "")
            salt = (self.locked or {}).get("salt") or saved.get("salt")
        if locked and (not password or not salt):
            raise Problem("This computer does not know the site's password. Press Password and type it.")
        parent = self._fetch_locked()
        work = os.path.join(DATA, "tmp")
        os.makedirs(work, exist_ok=True)
        tmp = tempfile.mkdtemp(prefix="lock-", dir=work)
        try:
            r = subprocess.run(["git", "-C", self.dir, "archive", "--format=tar", ref], capture_output=True,
                               creationflags=NO_WINDOW, timeout=600)
            if r.returncode != 0:
                raise Problem("Could not read the published files: %s" % r.stderr.decode("utf-8", "replace").strip())
            folder = os.path.join(tmp, "site")
            os.makedirs(folder)
            with tarfile.open(fileobj=io.BytesIO(r.stdout)) as tf:
                for m in tf.getmembers():
                    parts = m.name.split("/")
                    if not m.isfile() or any(x in ("", ".", "..") for x in parts) or parts[0] in (".git", ".github") \
                            or m.name in lock.SKIP:
                        continue
                    dest = os.path.join(folder, *parts)
                    os.makedirs(os.path.dirname(dest), exist_ok=True)
                    with open(dest, "wb") as f:
                        f.write(tf.extractfile(m).read())
            _, src, _ = self.git("rev-parse", ref)
            self.removed = lock.strip_folder(folder) if not images else 0
            try:
                if locked:
                    pages = lock.lock_folder(folder, password, salt, self.site.title, self.branch, src.strip(),
                                             self._details() if details is None else details, images)
                else:
                    lock.plain_folder(folder, self.branch, src.strip(), images)
                    pages = sum(1 for t in self.site.tabs)
            except lock.LockError as e:
                raise Problem(str(e))
            env = dict(os.environ, GIT_INDEX_FILE=os.path.join(tmp, "index"), GIT_TERMINAL_PROMPT="0")

            def g(*args):
                p = subprocess.run(["git", "--git-dir", os.path.join(self.dir, ".git"), "--work-tree", folder] + list(args),
                                   capture_output=True, env=env, creationflags=NO_WINDOW, timeout=1200)
                if p.returncode != 0:
                    raise Problem("Could not make the copy GitHub shows: %s" % (p.stderr.decode("utf-8", "replace").strip().splitlines() or ["git failed"])[-1])
                return p.stdout.decode("utf-8", "replace").strip()
            g("add", "-A", ".")
            tree = g("write-tree")
            if parent and g("rev-parse", parent + "^{tree}") == tree:
                return parent, False, pages
            what = " and ".join(x for x in ("locked" if locked else "", "no images" if not images else "") if x)
            sha = g("commit-tree", tree, "-m", "Site Publisher: copy shown on the website (%s)" % what, *(["-p", parent] if parent else []))
            c, out, err = self.git("push", "-q", "-f", "origin", "%s:refs/heads/%s" % (sha, lock.BRANCH), check=False, timeout=1200)
            if c != 0:
                raise Problem("The upload of the copy GitHub shows failed: %s" % ((err or out).splitlines()[-1] if (err or out) else "no answer"))
            self.git("update-ref", "refs/remotes/origin/" + lock.BRANCH, sha, check=False)
            return sha, True, pages
        finally:
            rmtree(tmp)

    def lock_info(self):
        return {"on": bool(self.locked), "known": bool(self.lock_known), "missing": bool(self.locked and self.locked.get("missing")),
                "public": self.visibility == "public", "canLock": not self.is_new,
                "sealed": bool(self.locked and self.source.get("sealed")), "waiting": bool(self.waiting)}

    def images_info(self):
        return {"off": bool(self.images_off), "canSet": not self.is_new,
                "needPassword": bool(self.locked and not self.lock_known),
                "public": self.visibility == "public" and not (self.locked and self.source.get("sealed"))}

    def images_count(self, files=None):
        """How many photos the site's pages have (or the pages in files), on how many pages, and how many bytes
        deleting them would save (the photos inside the pages plus picture files only they use)."""
        self.need()
        total = pages = saved = 0
        per = {}
        for t in self._photo_tabs(files):
            p = self.site.path(t["file"])
            text = engine.read_text(p)[0]
            n = lock.count_images(text)
            total += n
            pages += 1 if n else 0
            if n:
                per[t["file"]] = n
                saved += len(text.encode("utf-8")) - len(lock.strip_images(text)[0].encode("utf-8"))
        for f in self._unused_pictures(files, assume_stripped=True):
            try:
                saved += os.path.getsize(f)
            except OSError:
                pass
        return {"images": total, "pages": pages, "bytes": saved, "perPage": per,
                "allPages": sum(1 for t in self.site.tabs if os.path.isfile(self.site.path(t["file"])))}

    def _photo_tabs(self, files):
        s = self.site
        tabs = [t for t in s.tabs if os.path.isfile(s.path(t["file"]))]
        if files is None:
            return tabs
        want = {f.lower() for f in files}
        return [t for t in tabs if t["file"].lower() in want]

    def _picture_refs(self, text, page_path):
        """Picture files (full paths) that a page points to."""
        out = set()
        for ref in engine.read_page(text, page_path)["assets"]:
            if ref.lower().split("?")[0].endswith(lock.IMAGE_FILES):
                out.add(os.path.normcase(os.path.normpath(os.path.join(os.path.dirname(page_path), *ref.split("?")[0].split("/")))))
        return out

    def _unused_pictures(self, files, assume_stripped=False):
        """Picture files used by the pages in files (None: every page) and by no other page.
        assume_stripped: count as if those pages had already lost their photos."""
        s = self.site
        chosen = {t["file"] for t in self._photo_tabs(files)}
        theirs, others = set(), set()
        root = os.path.normcase(os.path.normpath(self.dir))
        for t in s.tabs:
            p = s.path(t["file"])
            if not os.path.isfile(p):
                continue
            text = engine.read_text(p)[0]
            refs = self._picture_refs(text, p)
            if t["file"] in chosen:
                theirs |= refs
                if not assume_stripped:
                    others |= self._picture_refs(lock.strip_images(text)[0], p)
            else:
                others |= refs
        return sorted(f for f in theirs - others if f.startswith(root + os.sep) and os.path.isfile(f))

    def strip_photos(self, files=None):
        """Delete the photos from the pages themselves (every page, or the ones in files), and delete the picture
        files no page uses any more. Shown as a change to look at first, like a drop."""
        self.need()
        with self.lock:
            s = self.site
            tabs = self._photo_tabs(files)
            if not tabs:
                raise Problem("Choose at least one page.")
            tree = self.checkpoint()
            gone_files = self._unused_pictures(files)
            items, total, saved = [], 0, 0
            for t in tabs:
                p = s.path(t["file"])
                text, enc = engine.read_text(p)
                new, n = lock.strip_images(text)
                if not n:
                    continue
                engine.write_text(p, new, enc)
                cut = len(text.encode("utf-8")) - len(new.encode("utf-8"))
                total, saved = total + n, saved + cut
                items.append({"name": os.path.basename(t["file"]), "label": t["label"], "file": t["file"],
                              "action": "photos", "source": "photos", "reviewing": True,
                              "message": "%d photo%s deleted, %s smaller." % (n, "" if n == 1 else "s", _mb(cut))})
            for f in gone_files:
                try:
                    saved += os.path.getsize(f)
                    os.remove(f)
                except OSError:
                    pass
            if gone_files:
                items.append({"name": "%d picture file%s" % (len(gone_files), "" if len(gone_files) == 1 else "s"),
                              "action": "photos", "source": "photos", "reviewing": True,
                              "message": "Deleted, because no page uses them any more: %s%s." % (
                                  ", ".join(os.path.basename(f) for f in gone_files[:4]),
                                  " and %d more" % (len(gone_files) - 4) if len(gone_files) > 4 else "")})
            if not items:
                raise Problem("There are no photos on %s." % ("these pages" if files is not None and len(tabs) > 1
                                                                 else "this page" if files is not None else "any page"))
            self.changed()
            self.review = {"tree": tree, "items": items, "source": "photos", "total": total, "saved": saved}
            self.say("Deleted %d photo%s from %d page%s (%s smaller). Keep it, then publish." % (
                total, "" if total == 1 else "s", len([i for i in items if i.get("file")]),
                "" if len([i for i in items if i.get("file")]) == 1 else "s", _mb(saved)))
            return items

    def images_set(self, on):
        """Put the photos on the live site (on=True) or take them off. Runs as a job, like Publish."""
        self.need()
        off = not on
        if self.is_new:
            raise Problem("Publish the website once first, then you can turn its images off.")
        if self.job["running"]:
            raise Problem("Wait for the current job to finish.")
        if off == self.images_off:
            raise Problem("The images are already off." if off else "The images are already on.")
        if self.locked and not self.lock_known:
            raise Problem("This site has a password that this computer does not know yet. Press Password and type it first.")
        self.job = {"running": True, "steps": [], "done": False, "error": "", "url": self.url,
                    "kind": "imagesoff" if off else "imageson"}
        threading.Thread(target=self._images_job, args=(off,), daemon=True).start()

    def _images_job(self, off):
        job = self.job
        try:
            with self.lock:
                self._step("Getting the published version from GitHub")
                err = self._fetch_source()
                if err:
                    raise Problem(NEED_PASSWORD_TEXT if err == NEED_PASSWORD else "Could not reach GitHub: %s" % err)
                before = self.served_on()
                if off or self.locked:
                    self._step("Taking the images out of every page" if off else "Putting the images back in every page")
                    sha, uploaded, _ = self._served_copy("origin/" + self.branch, images=not off)
                    job["removed"] = self.removed
                    if not before:
                        self._step("Switching the live site to the copy without images")
                        self.hub.set_source(self.repo, lock.BRANCH)
                    self.images_off = off
                    cfg = self.hub.served_config(self.repo)
                    if not cfg.get("missing"):
                        self.hub.served[self.repo] = cfg
                        if self.locked:
                            self.locked = cfg
                else:
                    # images back on and no password: GitHub shows the normal files again
                    self._step("Switching the live site back to the normal copy")
                    self.hub.set_source(self.repo, self.branch)
                    self._step("Removing the copy without images from GitHub")
                    self.git("push", "-q", "origin", "--delete", lock.BRANCH, check=False, timeout=300)
                    self.git("update-ref", "-d", "refs/remotes/origin/" + lock.BRANCH, check=False)
                    self.images_off = False
                    self.hub.served.pop(self.repo, None)
                    _, sha, _ = self.git("rev-parse", "origin/" + self.branch, check=False)
                    sha, uploaded = sha.strip(), True
            if uploaded or not before:
                self._wait_build(sha)
            if job.get("slow"):
                self._step("Uploaded. GitHub is still building, so the change shows within a few minutes")
            else:
                self._step("Images are off. Visitors see the pages without photos" if off else "Images are back on")
            job["steps"][-1]["done"] = True
            self.say(("Took %d photo%s off the live site." % (job.get("removed", 0), "" if job.get("removed", 0) == 1 else "s"))
                     if off else "Put the images back on the live site.", "good")
        except Problem as e:
            job["error"] = str(e)
            self.say(str(e), "bad")
        except Exception as e:
            traceback.print_exc()
            job["error"] = "Something went wrong: %s" % e
        finally:
            job["running"] = False
            job["done"] = True

    def lock_show(self):
        self.need(files=False)
        pw = self._saved_lock().get("password", "") if self.lock_known else ""
        return {"password": pw, "suggestion": lock.suggest(), "details": self._details()}

    def lock_remember(self, password):
        """Teach this computer the password of a site that already has one (set on another computer)."""
        self.need(files=False)
        password = (password or "").strip()
        if not self.locked:
            raise Problem("This site does not have a password.")
        if not self.locked.get("missing") and not lock.password_fits(password, self.locked):
            raise Problem("That is not this site's password.")
        self._remember_password(password, self.locked.get("salt") or lock.new_salt(), self.locked.get("details") or "")
        self.lock_known = True
        with self.lock:
            if self.waiting or (self.source.get("sealed") and not self.source.get("head")):
                err = self._fetch_source()
                if err == NEED_PASSWORD:
                    raise Problem("That password fits the website, but not the files on GitHub. They may have been "
                                  "locked with an older password.")
                if err:
                    raise Problem("Saved. The pages could not be downloaded yet (%s). Open the site again to retry." % err)
                if self.waiting:
                    self.git("checkout", "-q", "-f", "--no-track", "-B", self.branch, "origin/" + self.branch)
                    self.waiting = False
                    self.site = engine.Site(self.dir, self.repo)
                    self.site.url = self.site.url or self.url
                    self.say("Downloaded and unlocked the site's pages.", "good")
                elif not self.pending():
                    self.git("reset", "--quiet", "--hard", "origin/" + self.branch, check=False)
                    self.site = engine.Site(self.dir, self.repo)
                    self.site.url = self.site.url or self.url
        self.say("This computer now knows the site's password.", "good")

    def lock_set(self, password, details=None):
        """Turn the password on, or change it. Runs as a job, like Publish."""
        self.need(files=False)
        password = (password or "").strip()
        try:
            details = self._details() if details is None else lock.clean_link(details)
        except lock.LockError as e:
            raise Problem(str(e))
        if self.is_new:
            raise Problem("Publish the website once first, then give it a password.")
        if len(password) < 6:
            raise Problem("Use at least 6 characters.")
        if self.job["running"]:
            raise Problem("Wait for the current job to finish.")
        was = bool(self.locked)
        if was and self.lock_known and password == self._saved_lock().get("password"):
            raise Problem("That is already the password.")
        self.job = {"running": True, "steps": [], "done": False, "error": "", "url": self.url,
                    "kind": "lockchange" if was else "lockon"}
        threading.Thread(target=self._lock_job, args=(password, details), daemon=True).start()

    def lock_details(self, url):
        """Change only the Google Docs link on the password screen."""
        self.need(files=False)
        try:
            url = lock.clean_link(url)
        except lock.LockError as e:
            raise Problem(str(e))
        if not self.locked or not self.lock_known:
            raise Problem("Turn the password on first.")
        if self.job["running"]:
            raise Problem("Wait for the current job to finish.")
        if url == self._details():
            raise Problem("That is already the link.")
        self.job = {"running": True, "steps": [], "done": False, "error": "", "url": self.url, "kind": "lockdetails"}
        threading.Thread(target=self._lock_job, args=(self._saved_lock().get("password", ""), url), daemon=True).start()

    def _lock_job(self, password, details=""):
        job = self.job
        try:
            with self.lock:
                self._step("Getting the published version from GitHub")
                err = self._fetch_source()
                if err == NEED_PASSWORD:
                    # The old password is forgotten: lock again from the copy on this computer, if there is one.
                    if not self._has_commit():
                        raise Problem("The files on GitHub are locked with the old password, and this computer has no "
                                      "copy of them, so they cannot be opened without it. Type the old password instead.")
                    self.git("update-ref", "refs/remotes/origin/" + self.branch, "HEAD")
                elif err:
                    raise Problem("Could not reach GitHub: %s" % err)
                _, ahead, _ = self.git("rev-list", "--count", "origin/%s..HEAD" % self.branch, check=False)
                if ahead.strip() not in ("", "0"):
                    raise Problem("An earlier publish did not finish uploading. Press Publish first, then set the password.")
                was = bool(self.locked)
                before = self.served_on()
                salt = (self.locked or {}).get("salt") or self._saved_lock().get("salt") or lock.new_salt()
                key = self._derive(password, salt)
                reseal = self._needs_reroot(key)
                if reseal:
                    # Nothing from before the password (or from the old password) stays readable on GitHub.
                    self.git("update-ref", "refs/remotes/origin/" + self.branch, self._reroot())
                self._step("Locking the pages with the password")
                sha, uploaded, pages = self._served_copy("origin/" + self.branch, password, salt, details, locked=True)
                self._remember_password(password, salt, details)
                if not before:
                    self._step("Switching the live site to the locked copy")
                    self.hub.set_source(self.repo, lock.BRANCH)
                cfg = self.hub.served_config(self.repo)
                self.locked = cfg if not cfg.get("missing") else {"salt": salt, "sourceBranch": self.branch}
                self.hub.served[self.repo] = self.locked
                self.lock_known = True
                if reseal:
                    self._step("Locking your original files on GitHub too")
                    self._push_sealed(key, salt)
                self._default_branch(lock.BRANCH)
                job["pages"] = pages
            if uploaded or not before:
                self._wait_build(sha)
            if job["kind"] == "lockdetails":
                self._step("The password screen shows the new link")
                job["steps"][-1]["done"] = True
                self.say("Updated the Google Docs link on the password screen.", "good")
                return
            if job.get("slow"):
                self._step("Uploaded. GitHub is still building, so the password screen appears within a few minutes")
            else:
                self._step("Password is on" if not was else "New password is live")
            job["steps"][-1]["done"] = True
            self.say(("Password turned on for %d page%s." if not was else "Changed the password on %d page%s. "
                      "Everyone has to type the new one.") % (pages, "" if pages == 1 else "s"), "good")
        except Problem as e:
            job["error"] = str(e)
            self.say(str(e), "bad")
        except Exception as e:
            traceback.print_exc()
            job["error"] = "Something went wrong: %s" % e
        finally:
            job["running"] = False
            job["done"] = True

    def lock_off(self):
        self.need(files=False)
        if not self.locked:
            raise Problem("This site does not have a password.")
        if self.job["running"]:
            raise Problem("Wait for the current job to finish.")
        self.job = {"running": True, "steps": [], "done": False, "error": "", "url": self.url, "kind": "lockoff"}
        threading.Thread(target=self._unlock_job, daemon=True).start()

    def _unlock_job(self):
        job = self.job
        try:
            with self.lock:
                self._step("Getting the published version from GitHub")
                err = self._fetch_source()
                if err == NEED_PASSWORD:
                    if not self._has_commit():
                        raise Problem(NEED_PASSWORD_TEXT)
                    self.git("update-ref", "refs/remotes/origin/" + self.branch, "HEAD")
                elif err:
                    raise Problem("Could not reach GitHub: %s" % err)
                if self.source.get("sealed"):
                    self._step("Putting your original files back on GitHub")
                    self._push_plain()
                self._default_branch(self.branch)
                if self.images_off:
                    # The images stay off: the copy GitHub shows is made again, without the password.
                    self._step("Making the pages open without a password (images stay off)")
                    sha, _, _ = self._served_copy("origin/" + self.branch, locked=False)
                    cfg = self.hub.served_config(self.repo)
                    self.hub.served[self.repo] = cfg if not cfg.get("missing") else {"images": False}
                else:
                    self._step("Switching the live site back to the normal copy")
                    self.hub.set_source(self.repo, self.branch)
                    self._step("Removing the locked copy from GitHub")
                    self.git("push", "-q", "origin", "--delete", lock.BRANCH, check=False, timeout=300)
                    self.git("update-ref", "-d", "refs/remotes/origin/" + lock.BRANCH, check=False)
                    self.hub.served.pop(self.repo, None)
                    _, sha, _ = self.git("rev-parse", "origin/" + self.branch, check=False)
                self.locked, self.lock_known = None, False
                (self.settings.get("locks") or {}).pop(self._lock_key(), None)
                self.save_settings()
            self._wait_build(sha.strip())
            self._step("The password is off. Anyone with the link can open the site")
            job["steps"][-1]["done"] = True
            self.say("Turned the password off.", "good")
        except Problem as e:
            job["error"] = str(e)
            self.say(str(e), "bad")
        except Exception as e:
            traceback.print_exc()
            job["error"] = "Something went wrong: %s" % e
        finally:
            job["running"] = False
            job["done"] = True

    # --- a brand-new page, made by Claude ------------------------------------------------
    # What every page and the index page should have. Site Publisher does not add these itself: they are asked of
    # the AI that makes or edits the page, so they are part of the page from the start.
    SECTION_RULE = ("Every page needs a row of section buttons near the top: one button per section, each linking to "
                    "that section's id. The row stays at the top of the screen while I scroll (position: sticky). As I "
                    "scroll, the button of the section I am reading is highlighted in blue. If the row is wider than the "
                    "screen, it scrolls sideways inside itself (never the whole page) to keep the highlighted button in "
                    "view, but not while I am sliding the row myself.")
    SEARCH_RULE = ("Make sure the index page has a search box above the cards. It filters the cards as I type, matching "
                   "each card's number, title, description and labels. It must read the cards that are on the page when "
                   "it loads (not a fixed list), because my Site Publisher app adds and removes cards later. Hide a "
                   "heading when none of its cards match, show \"No matches\" when nothing matches, focus the box with "
                   "the / key and clear it with Esc. Do not change the cards themselves.")
    MD_TEMPLATE = (
        "# Instructions for a new page\n\n"
        "## What the page is\n\n"
        "- What to make the page from (for example: the lecture PDF I attach).\n"
        "- What goes on it: every board line typed out, every sketch redrawn, the original photos alongside.\n"
        "- Math typeset, shorthand written out in full.\n\n"
        "## Every page must have\n\n"
        "- One self-contained .html file that works offline.\n"
        "- A link back to index.html.\n"
        "- {section}\n"
        "- A card block in the <head>, so Site Publisher can make the index card:\n\n"
        "```html\n"
        "<script type=\"application/json\" id=\"site-card\">\n"
        "{{\"num\": \"Lecture 9\", \"title\": \"...\", \"text\": \"topic · topic · topic\",\n"
        " \"date\": \"2026-10-19\", \"textbook\": \"Devore §3.5-3.6\", \"pages\": 12,\n"
        " \"images\": 30, \"tab\": \"Lecture 9 · Short Name\"}}\n"
        "</script>\n"
        "```\n\n"
        "## If you change the index page\n\n"
        "- {search}\n")

    NEW_ASK = ("I want a new page for my \"{title}\" lecture-notes site.\n\n"
               "Follow the attached instructions file ({md}) exactly. {extra}"
               "Whatever the instructions file says, the page must also have this: {section}\n\n"
               "Start by asking me for the lecture PDF, and begin as soon as I attach it.\n\n"
               "When the page is finished, save the finished .html file itself (not only a zip) into the attached "
               "folder. My Site Publisher app picks it up from there, adds the tab and the index card, and shows me "
               "a preview, so you do not need to hand me an updated index.html.")

    def inbox_dir(self):
        return os.path.join(EXCHANGE, "New pages", self.repo)

    # --- an instructions file, written by Claude after it interviews you ----------------------
    # Site Publisher puts a brief (the interview to run and the file to write), its starting file, the site's index
    # page and a list of the pages into "For Claude\New instructions\Read these", and opens Claude on that folder.
    # Claude asks its questions, then saves the finished .md into "New instructions"; Site Publisher notices it there.
    MD_BRIEF = """# Write my instructions file for "{title}"

My Site Publisher app gives an instructions file (.md) to an AI every time I make a new page for my lecture-notes
website, together with the lecture material for that page. Your job is to write that instructions file. It has to be
complete and precise: the AI that makes the pages follows it word for word and cannot ask me anything.

{note}Do this in two parts.

## Part 1: interview me first

Do not write the file yet. Ask me questions in short rounds of 2 to 4 questions. Whenever you have a tool for
multiple-choice questions (a pop-up with options I can click), use it: give sensible options, say which one you
recommend, and leave room for my own answer. Wait for my answers before the next round. Cover at least:

1. **The course:** code and name, school, term, instructor, and how it is organised (lectures, sections, chapters, tests).
2. **The textbook:** title, edition and authors, and how a page should cite it (section, page, figure and example numbers).
3. **What each page is made from:** photos of the whiteboard in a lecture PDF, slides, typed notes or a textbook section,
   and what to do with parts that are blurry or unreadable.
4. **What goes on a page, and in what order:** the board work typed out with shorthand written in full, definitions and
   theorems, worked examples, my instructor's notation and conventions, a short explanation after each board, summaries,
   key-formula boxes, practice problems with hidden answers, links to related pages.
5. **Visuals and simulations:** which kinds suit this subject (redrawn diagrams, graphs, 3-D figures I can drag to rotate,
   sliders that change a value and redraw, step-by-step animations, probability or data simulators, small calculators),
   how many per page, where they go, and how they must work on a phone or iPad.
6. **Math:** how it is typeset so the page works offline (nothing loaded from the internet), and any notation rules.
7. **The original photos:** whether to include them, for example as tap-to-enlarge thumbnails with their PDF page numbers,
   and whether they stay pinned beside the text while I scroll.
8. **Look and feel:** colours, fonts, light or dark, width, and what it should match in the attached index.html.
9. **Anything I always want, or never want.**

Keep going until you could write the file without guessing (usually 4 to 6 rounds). Then show me a short summary of my
answers and let me correct it.

## Part 2: write the file

Write one detailed .md file, organised with headings, written as direct instructions to the AI that makes the pages.

- Start from the attached "Site Publisher starting file.md"{base}. Keep its "Every page must have" and "If you change
  the index page" sections word for word, because Site Publisher depends on them: one self-contained .html file that
  works offline, a link back to index.html, the row of section buttons described there, and the site-card block in the
  page's <head>.
- Add everything from the interview, and be specific: exact rules, the order of the sections on a page, a description
  of each kind of visual and simulation and exactly how it should behave, and how to cite the textbook.
- End with a checklist the AI must go through before it hands over a page.
- Use the attached index.html{pages} so new pages match the site.

{deliver}
"""
    MD_SAVE = ("When the file is finished, save it into the folder I attached (the \"New instructions\" folder itself, "
               "not \"Read these\") as one .md file with a short, clear name, for example \"math-2321-calc-3.md\". "
               "Do not zip it. My Site Publisher app picks it up from that folder by itself.")
    MD_DOWNLOAD = ("When the file is finished, give it to me as one .md file to download (not only as text in the chat), "
                   "with a short, clear name such as \"math-2321-calc-3.md\". I add it to Site Publisher by dropping it "
                   "on its window.")

    def md_dir(self):
        return os.path.join(EXCHANGE, "New instructions")

    def md_setup(self, kind="claude", base="", note=""):
        """Get the brief and the files Claude reads ready, and the link that opens Claude on them."""
        self.need()
        with self.lock:
            d = self.md_dir()
            ref = os.path.join(d, "Read these")
            os.makedirs(ref, exist_ok=True)
            for n in os.listdir(ref):                 # our own copies from last time
                q = os.path.join(ref, n)
                if os.path.isfile(q):
                    try:
                        os.remove(q)
                    except OSError:
                        pass
            attach = []

            def put(name, data):
                dest = os.path.join(ref, name)
                with open(dest, "wb") as f:
                    f.write(data)
                attach.append(dest)

            put("Site Publisher starting file.md",
                self.MD_TEMPLATE.format(section=self.SECTION_RULE, search=self.SEARCH_RULE).encode("utf-8"))
            basefile = ""
            if base:
                bp = self._instr_path(base)
                if not bp:
                    raise Problem("That instructions file is not there any more.")
                basefile = os.path.basename(bp)
                with open(bp, "rb") as f:
                    put("My current file - " + basefile, f.read())
            s = self.site
            ix = s.index_tab()
            if ix:
                with open(s.path(ix["file"]), "rb") as f:
                    put("index.html", f.read())
            cards = s.cards()
            lines = []
            for t in s.tabs:
                c = cards.get(os.path.basename(t["file"]).lower())
                if c is not None:
                    lines.append("%s | %s | %s" % (c.num, c.title, " · ".join(c.meta)))
            if lines:
                put("Pages already on the site.txt",
                    ("Pages already on the site (number | title | labels):\n\n" + "\n".join(lines) + "\n").encode("utf-8"))
            gpt = kind == "gpt"
            note = (note or "").strip()
            brief = self.MD_BRIEF.format(
                title=s.title,
                note=("What I want to tell you first: %s\n\n" % note) if note else "",
                base=(' and the attached copy of my current file ("My current file - %s"): keep what still fits and '
                      'improve the rest' % basefile) if basefile else "",
                pages=" and the list of pages already on the site" if lines else "",
                deliver=self.MD_DOWNLOAD if gpt else self.MD_SAVE)
            put("Brief - how to write my instructions file.md", brief.encode("utf-8"))
            # files already sitting in the folder are not news
            self._md_mark(self._md_scan(all_files=True))
            short = ('Read the attached "Brief - how to write my instructions file.md" and follow it exactly. '
                     'Start with Part 1: interview me about my "%s" course before you write anything.' % s.title)
            self._md_link = "claude://cowork/new?q=%s&folder=%s%s" % (
                quote(short, safe=""), quote(d, safe=""), "".join("&file=" + quote(p, safe="") for p in attach))
            self._md_chat = "claude://claude.ai/new?q=%s" % quote(brief[:12000], safe="")
            return {"folder": d, "ask": brief, "attached": [os.path.basename(p) for p in attach], "refFolder": ref}

    def _md_scan(self, all_files=False):
        """Finished instructions files in the New instructions folder (not in Read these): [(path, sig)]."""
        d = self.md_dir()
        out = []
        if not os.path.isdir(d):
            return out
        now = time.time()
        for n in sorted(os.listdir(d)):
            p = os.path.join(d, n)
            if not n.lower().endswith((".md", ".txt")) or not os.path.isfile(p):
                continue
            try:
                st = os.stat(p)
            except OSError:
                continue
            if not all_files and now - st.st_mtime < 3:        # still being written
                continue
            out.append((p, "%d-%d" % (st.st_mtime_ns, st.st_size)))
        return out

    def _md_mark(self, items):
        seen = self.settings.setdefault("mdinbox", {})
        for p, sig in items:
            seen[p] = sig
        self.save_settings()

    def md_ready(self):
        seen = self.settings.get("mdinbox") or {}
        return [(p, sig) for p, sig in self._md_scan() if seen.get(p) != sig]

    def md_take(self, use=True):
        """Copy the instructions file(s) Claude saved into the instructions folder. A different file with the same
        name is kept: the new one gets -2, -3 ... added to its name."""
        with self.lock:
            items = self.md_ready()
            if not items:
                raise Problem("There is no new instructions file waiting.")
            saved = []
            for p, _ in items:
                with open(p, "rb") as f:
                    data = f.read()
                name, _ = self.add_instructions(os.path.basename(p), data, rename=True,
                                                use=bool(use and self.repo and len(items) == 1))
                saved.append(name)
            self._md_mark(self._md_scan(all_files=True))
            out = self.new_page_info() if self.site else {}
            out.update(savedFiles=saved, used=bool(use and self.repo and len(items) == 1))
            return out

    def md_ignore(self):
        self._md_mark(self._md_scan(all_files=True))

    def instruction_files(self):
        """Instruction files to choose from: the ones shipped with the app plus any the user added."""
        out = []
        own = os.path.join(DATA, "instructions")
        for d in (own, INSTR_DIR):
            try:
                for n in sorted(os.listdir(d)):
                    if n.lower().endswith((".md", ".txt")) and n not in [x["name"] for x in out]:
                        out.append({"name": n, "path": os.path.join(d, n)})
            except OSError:
                pass
        return out

    def instruction_choice(self):
        files = self.instruction_files()
        saved = (self.settings.get("instructions") or {}).get(self.repo)
        for f in files:
            if f["name"] == saved:
                return f, files
        # guess: the file that shares the most words with this site
        s = self.site
        ix = s.index_tab()
        mine = set(re.findall(r"[a-z0-9]{4,}", (self.repo + " " + s.title + " " + (ix["label"] if ix else "")).lower()))
        best, score = None, 0
        for f in files:
            try:
                with open(f["path"], encoding="utf-8") as fh:
                    head = fh.readline()
            except OSError:
                continue
            words = set(re.findall(r"[a-z0-9]{4,}", (f["name"] + " " + head).lower()))
            n = len(mine & words)
            if n > score:
                best, score = f, n
        return best, files

    def new_page_info(self):
        self.need()
        best, files = self.instruction_choice()
        return {"files": [f["name"] for f in files], "chosen": best["name"] if best else "", "folder": self.inbox_dir(),
                "instrFolder": INSTR_DIR,
                "template": self.MD_TEMPLATE.format(section=self.SECTION_RULE, search=self.SEARCH_RULE)}

    @staticmethod
    def _instr_name(name):
        """A safe file name for an instructions file: no folders, ends in .md (or .txt)."""
        if not (name or "").strip():
            raise Problem("Give the file a name.")
        name = re.sub(r"[/\\]", "", engine.safe_name(name.strip())).strip()
        if not name or name in (".md", ".txt"):
            raise Problem("Give the file a name.")
        if not name.lower().endswith((".md", ".txt")):
            name = re.sub(r"(?i)\.(markdown|text|html?)$", "", name) + ".md"
        return name

    def _instr_path(self, name):
        """Where an existing instructions file lives (the app's instructions folder, or the older one), or None."""
        for f in self.instruction_files():
            if f["name"].lower() == name.lower():
                return f["path"]
        return None

    def add_instructions(self, name, data, overwrite=False, rename=False, use=True):
        """Save an instructions file into the app's instructions folder (next to Site Publisher.bat).
        A different file with the same name is not replaced unless overwrite (Exists is raised); rename keeps both."""
        name = self._instr_name(name)
        os.makedirs(INSTR_DIR, exist_ok=True)
        dest = os.path.join(INSTR_DIR, name)
        old = self._instr_path(name)
        if old:
            with open(old, "rb") as f:
                same = f.read() == data
            if not same and rename:
                stem, ext = os.path.splitext(name)
                k = 2
                while self._instr_path("%s-%d%s" % (stem, k, ext)):
                    k += 1
                name = "%s-%d%s" % (stem, k, ext)
                dest = os.path.join(INSTR_DIR, name)
            elif not same and not overwrite:
                raise Exists("There is already an instructions file called %s." % name)
            elif same or overwrite:
                dest = old                         # update it where it is
        with open(dest, "wb") as f:
            f.write(data)
        if use and self.repo:
            self.settings.setdefault("instructions", {})[self.repo] = name
            self.save_settings()
        return name, dest

    def read_instructions(self, name):
        p = self._instr_path(name or "")
        if not p:
            raise Problem("That instructions file is not there any more.")
        with open(p, "rb") as f:
            raw = f.read()
        text = raw.decode("utf-8-sig", "replace")
        folder = "instructions" if os.path.normcase(os.path.dirname(p)) == os.path.normcase(INSTR_DIR) else "older"
        return {"name": os.path.basename(p), "text": text, "path": p, "folder": folder}

    def save_instructions(self, name, text, original="", overwrite=False, use=False):
        """Save typed instructions: a new file (original empty) or changes to the file called original."""
        name = self._instr_name(name)
        data = (text or "").replace("\r\n", "\n").encode("utf-8")
        if original:
            src = self._instr_path(original)
            if not src:
                raise Problem("That instructions file is not there any more.")
            if name.lower() == original.lower():
                with open(src, "wb") as f:
                    f.write(data)
                saved = os.path.basename(src)
            else:                                  # renamed while editing: save under the new name, leave the old one
                saved, _ = self.add_instructions(name, data, overwrite=overwrite, use=False)
        else:
            saved, _ = self.add_instructions(name, data, overwrite=overwrite, use=False)
        if use and self.repo:
            self.settings.setdefault("instructions", {})[self.repo] = saved
            self.save_settings()
        out = self.new_page_info() if self.site else {}
        out["saved"] = saved
        out["path"] = self._instr_path(saved)
        return out

    def use_instructions(self, name):
        if not self._instr_path(name or ""):
            raise Problem("That instructions file is not there any more.")
        self.settings.setdefault("instructions", {})[self.repo] = self._instr_name(name)
        self.save_settings()
        return self.new_page_info()

    GPT_ASK = ("I want a new page for my \"{title}\" lecture-notes site.\n\n"
               "Follow the attached instructions file ({md}) exactly. {extra}"
               "Whatever the instructions file says, the page must also have this: {section}\n\n"
               "Start by asking me for the lecture PDF, and begin as soon as I attach it.\n\n"
               "When the page is finished, give me the finished page as one .html file to download (not only a zip, "
               "and not only as text in the chat). I add it to the site with my Site Publisher app, which makes the "
               "tab and the index card itself, so you do not need to hand me an updated index.html.")

    def new_page_setup(self, md_name, kind="claude"):
        """Put the instructions (and what Claude or ChatGPT needs to know about the site) in a folder."""
        self.need()
        with self.lock:
            files = self.instruction_files()
            md = next((f for f in files if f["name"] == md_name), None)
            if md is None:
                raise Problem("Choose an instructions file first.")
            self.settings.setdefault("instructions", {})[self.repo] = md["name"]
            self.save_settings()
            d = self.inbox_dir()
            os.makedirs(d, exist_ok=True)
            attach = []
            dest = os.path.join(d, md["name"])
            shutil.copyfile(md["path"], dest)
            attach.append(dest)
            s = self.site
            ix = s.index_tab()
            extra = ""
            if ix:
                dest = os.path.join(d, "index.html")
                shutil.copyfile(s.path(ix["file"]), dest)
                attach.append(dest)
                cards = s.cards()
                lines = []
                for t in s.tabs:
                    c = cards.get(os.path.basename(t["file"]).lower())
                    if c is not None:
                        lines.append("%s | %s | %s | %s" % (c.num, c.title, " · ".join(c.meta), os.path.basename(t["file"])))
                if lines:
                    dest = os.path.join(d, "Pages already on the site.txt")
                    with open(dest, "w", encoding="utf-8") as f:
                        f.write("Pages already on the site (number | title | labels | file name):\n\n" + "\n".join(lines) + "\n")
                    attach.append(dest)
                extra = ("The current index.html and a list of the pages already on the site are attached too, so the "
                         "new page matches the others. ")
            # anything already in the folder is old news
            self._inbox_mark(self._inbox_scan(all_files=True))
            ask = (self.GPT_ASK if kind == "gpt" else self.NEW_ASK).format(title=s.title, md=md["name"], extra=extra,
                                                                          section=self.SECTION_RULE)
            self._new_link = "claude://cowork/new?q=%s&folder=%s%s" % (
                quote(ask, safe=""), quote(d, safe=""), "".join("&file=" + quote(p, safe="") for p in attach))
            self._new_chat = "claude://claude.ai/new?q=%s" % quote(ask, safe="")
            return {"folder": d, "md": md["name"], "ask": ask, "attached": [os.path.basename(p) for p in attach]}

    def _inbox_scan(self, all_files=False):
        """Finished pages (and zips) sitting in the new-pages folder: [(path, 'mtime-size')]."""
        d = self.inbox_dir()
        out = []
        if not os.path.isdir(d):
            return out
        now = time.time()
        for root, dirs, names in os.walk(d):
            if root[len(d):].count(os.sep) >= 2:
                dirs[:] = []
            for n in names:
                low = n.lower()
                if not low.endswith((".html", ".htm", ".zip")) or low in ("index.html", "index.htm"):
                    continue
                p = os.path.join(root, n)
                try:
                    st = os.stat(p)
                except OSError:
                    continue
                if not all_files and now - st.st_mtime < 3:      # still being written
                    continue
                out.append((p, "%d-%d" % (st.st_mtime_ns, st.st_size)))
        return out

    def _inbox_mark(self, items):
        seen = self.settings.setdefault("inbox", {}).setdefault(self.repo, {})
        for p, sig in items:
            seen[p] = sig
        self.save_settings()

    def inbox_ready(self):
        if not self.site:
            return []
        seen = (self.settings.get("inbox") or {}).get(self.repo, {})
        items = [(p, sig) for p, sig in self._inbox_scan() if seen.get(p) != sig]
        pages = [x for x in items if not x[0].lower().endswith(".zip")]
        return pages or items            # a zip only counts when there is no loose page

    def inbox_take(self):
        with self.lock:
            items = self.inbox_ready()
            if not items:
                raise Problem("There is no new page waiting.")
            files = []
            d = self.inbox_dir()
            for p, _ in items:
                with open(p, "rb") as f:
                    files.append((os.path.relpath(p, d).replace(os.sep, "/"), f.read()))
                if not p.lower().endswith(".zip"):          # pictures that sit next to the page
                    try:
                        text = files[-1][1].decode("utf-8-sig", "replace")
                        for ref in engine.read_page(text, p)["assets"]:
                            ap = os.path.normpath(os.path.join(os.path.dirname(p), *ref.split("/")))
                            if os.path.isfile(ap):
                                with open(ap, "rb") as f:
                                    files.append((os.path.relpath(ap, d).replace(os.sep, "/"), f.read()))
                    except Exception:
                        pass
            res = self.import_files(files, source="claude")
            self._inbox_mark(self._inbox_scan(all_files=True))
            return res

    def inbox_ignore(self):
        self._inbox_mark(self._inbox_scan(all_files=True))

    # --- quick fix ---------------------------------------------------------------------
    def quick_fix(self):
        """Check this computer's copy, GitHub and the live site; repair what can be repaired."""
        self.need()
        from concurrent.futures import ThreadPoolExecutor
        with self.lock:
            rep = []

            def add(level, title, detail="", action=""):
                rep.append({"level": level, "title": title, "detail": detail, "action": action})
            s = self.site
            gd = os.path.join(self.dir, ".git")

            # 1. this computer's copy
            lockfile = os.path.join(gd, "index.lock")
            if os.path.isfile(lockfile) and time.time() - os.path.getmtime(lockfile) > 60:
                try:
                    os.remove(lockfile)
                    add("fixed", "Cleared a stuck lock", "An earlier run was interrupted and left the site locked.")
                except OSError:
                    add("bad", "The site's files are locked", "Close other programs using the site folder, then try again.")
            if os.path.isdir(os.path.join(gd, "rebase-merge")) or os.path.isdir(os.path.join(gd, "rebase-apply")):
                self.git("rebase", "--abort", check=False)
                add("fixed", "Finished cleaning up an interrupted publish")
            if os.path.isfile(os.path.join(gd, "MERGE_HEAD")):
                self.git("merge", "--abort", check=False)
                add("fixed", "Finished cleaning up an interrupted update")

            # 2. cards, totals, tab bar, zoom
            shell_path = s.path("index.html")
            old_shell = engine.read_text(shell_path)[0] if os.path.isfile(shell_path) and s.layout == "tabs" else ""
            tree0 = self.checkpoint()
            s.notes = []
            s.build(self.url)
            notes = list(s.notes)
            tree1 = self.checkpoint()
            n_before = len(rep)
            if tree1 != tree0:
                _, names, _ = self.git("diff", "--name-only", "-z", tree0, tree1, check=False)
                names = [n for n in names.split("\0") if n]
                ix = s.index_tab()
                if "index.html" in names and s.layout == "tabs":
                    add("fixed", "Rebuilt the tab bar",
                        "Clicking a card now switches to that page's tab, and every page loads its newest copy."
                        if "t.v ?" not in old_shell else "It did not match your pages.")
                if ix and ix["file"] in names:
                    add("fixed", "Corrected the index page", " ".join(notes) or "Its totals were out of date.")
                pages = [n for n in names if n.startswith("pages/") and n.lower().endswith((".html", ".htm"))
                         and not (ix and n == ix["file"])]
                if pages:
                    add("fixed", "Applied the %d%% zoom to %d page%s" % (s.zoom, len(pages), "" if len(pages) == 1 else "s"))
                if len(rep) == n_before:
                    add("fixed", "Tidied the site's settings file")
                for n in notes:
                    self.say(n)
            else:
                add("ok", "Cards, totals, tab bar and zoom are correct")
            for x in [i for i in s.health() if i["level"] == "warn"] + s.broken_links():
                add("warn", x["text"], "", "")

            # 3. GitHub
            if self.is_new:
                add("info", "This website is not on GitHub yet", "Press Publish to put it online.", "publish")
                return rep
            err = self._fetch_source(timeout=120)
            if err == NEED_PASSWORD:
                add("warn", "This site's files on GitHub are locked with a password this computer does not know",
                    "Press Password and type it.")
                return rep
            if err:
                add("warn", "Could not reach GitHub", "Check your internet connection, then run Quick fix again. (%s)" % err)
                return rep
            _, behind, _ = self.git("rev-list", "--count", "HEAD..origin/" + self.branch, check=False)
            _, ahead, _ = self.git("rev-list", "--count", "origin/%s..HEAD" % self.branch, check=False)
            behind, ahead = int(behind or 0), int(ahead or 0)
            pend = [p for p in self.pending() if p[1] != "README.md"]
            if behind and not pend and not ahead:
                self.git("reset", "--quiet", "--hard", "origin/" + self.branch, check=False)
                self.site = s = engine.Site(self.dir, self.repo)
                s.url = s.url or self.url
                add("fixed", "Picked up %d newer change%s from GitHub" % (behind, "" if behind == 1 else "s"),
                    "The site was changed somewhere else since this copy was downloaded.")
            elif behind:
                add("warn", "GitHub has newer changes than this computer",
                    "You also have changes here that are not published. Publishing combines the two.")
            if pend or ahead:
                n = len(pend)
                add("todo", ("%d file%s waiting to be published" % (n, "" if n == 1 else "s")) if n
                    else "A publish did not finish uploading",
                    "Nothing here is online until you publish.", "publish")

            live_ref = "origin/" + self.branch
            if self.served_on():
                if self.locked and not self.lock_known:
                    add("warn", "This site has a password, but this computer does not know it",
                        "Press Password and type it, so new pages can be locked too.")
                if self._fetch_locked():
                    live_ref = "refs/remotes/origin/" + lock.BRANCH
                    _, cfg, _ = self.git("show", "%s:%s" % (live_ref, lock.CONFIG), check=False)
                    try:
                        src = json.loads(cfg).get("sourceCommit", "")
                    except ValueError:
                        src = ""
                    _, pub, _ = self.git("rev-parse", "origin/" + self.branch, check=False)
                    if src and src != pub.strip() and not (pend or ahead):
                        add("todo", "The copy on the website is older than what you published",
                            "Visitors still see the previous version. Publishing makes it again from the newest one.", "publish")
                    elif not (pend or ahead):
                        if self.locked:
                            add("ok", "Password is on", "Every page on the live site is locked with your password.")
                    if self.locked and not self.source.get("sealed"):
                        add("todo", "Your original pages on GitHub are not locked",
                            "Anyone can still download them from github.com without the password. Publishing locks them too.",
                            "publish")
                    elif self.locked:
                        add("ok", "The files on GitHub are locked too",
                            "Downloading the site from github.com only gives locked pages.")
                        if self.images_off:
                            add("ok", "Images are off", "The live site shows the pages without their photos.")
                else:
                    add("bad", "The copy the website shows is missing on GitHub",
                        "GitHub has nothing to show. Publishing makes it again.", "publish")

            # 4. the live site
            _, sha, _ = self.git("rev-parse", live_ref, check=False)
            sha = sha.strip()
            status, commit, berr = self.hub.latest_build(self.repo)
            if status == "errored":
                add("bad", "GitHub could not build the site", (berr or "GitHub reported an error.") +
                    " Asking it to build again usually clears this.", "rebuild")
            elif status in ("queued", "building"):
                add("info", "GitHub is still building your last publish", "Give it a minute, then run Quick fix again.", "again")
            _, listing, _ = self.git("ls-tree", "-r", "-l", "-z", live_ref, check=False)
            sizes = {}
            for row in listing.split("\0"):
                m = re.match(r"\d+ blob [0-9a-f]+\s+(\d+)\t(.*)$", row)
                if m:
                    sizes[m.group(2)] = int(m.group(1))
            ix = s.index_tab()
            small = [f for f in ("site.json", "index.html", ix["file"] if ix else "") if f in sizes]
            big = [f for f in sizes if f.startswith("pages/") and f.lower().endswith((".html", ".htm")) and f not in small]
            base = self.url if self.url.endswith("/") else self.url + "/"

            def u(f):
                return base + "/".join(quote(x, safe="") for x in f.split("/"))

            def want(f):
                r = subprocess.run(["git", "-C", self.dir, "cat-file", "blob", "%s:%s" % (live_ref, f)],
                                   capture_output=True, creationflags=NO_WINDOW)
                return r.stdout

            def check_small(f):
                if FAKE:
                    got = b"stale" if os.environ.get("SP_FAKE_LIVE") == "stale" else want(f)
                else:
                    got = self.hub.live(u(f))
                return f, (None if got is None else got == want(f))

            def check_big(f):
                if FAKE:
                    return f, True
                n = self.hub.live(u(f), head=True)
                return f, (None if n is None else (True if n == -1 else n == sizes[f]))
            with ThreadPoolExecutor(max_workers=8) as ex:
                res = list(ex.map(check_small, small)) + list(ex.map(check_big, big))
            unreachable = [f for f, ok in res if ok is None]
            differ = [f for f, ok in res if ok is False]
            if res and len(unreachable) == len(res):
                add("warn", "Could not reach the live site", "Check your internet connection. Your files on GitHub are fine.")
            elif differ:
                names = ", ".join(os.path.basename(f) for f in differ[:3]) + (" and %d more" % (len(differ) - 3) if len(differ) > 3 else "")
                if status in ("queued", "building") or (commit and commit != sha):
                    add("info", "The live site has not caught up yet", "%d file%s still show the older version (%s). "
                        "GitHub is still working on your last publish." % (len(differ), "" if len(differ) == 1 else "s", names), "again")
                else:
                    add("bad", "The live site does not match what you published",
                        "%d file%s differ (%s). Asking GitHub to build again fixes this." % (len(differ), "" if len(differ) == 1 else "s", names), "rebuild")
            elif res:
                add("ok", "The live site matches what you published",
                    "All %d files checked. If a page still looks old on your screen, it is your browser showing a copy it "
                    "saved earlier: use Open the live site fresh." % len(res), "fresh")
            return rep

    def rebuild_on_github(self):
        self.need()
        if self.is_new:
            raise Problem("This website is not on GitHub yet.")
        self.hub.request_build(self.repo)
        self.say("Asked GitHub to build the site again. It usually takes under a minute.", "good")

    def fresh_copy(self):
        """Throw the local copy away and download the site again."""
        self.need()
        with self.lock:
            if self.is_new:
                raise Problem("This website is not on GitHub yet, so there is nothing to download.")
            repo = self.repo
            self.site = None
            self.review = None
            rmtree(self.dir)
        self.open(repo)
        self.say("Downloaded a fresh copy of the site from GitHub.", "good")

    # --- sign out and uninstall -----------------------------------------------------------
    # Site Publisher has no account of its own: it uses the GitHub CLI's sign-in on this computer.
    # Signing out therefore signs the GitHub CLI (and Git, which uses it) out on this computer.
    # Uninstalling deletes the app folder, its data folder, the folder for Claude and the desktop shortcut;
    # it never touches the websites on GitHub, and leaves Python, Git and the GitHub CLI installed.
    def _close(self):
        """Forget the open site. Its files stay on this computer."""
        self.site, self.review, self.repo, self.dir, self.url, self.is_new = None, None, "", "", "", False
        self.exports, self.locked, self.lock_known, self.source, self.waiting = {}, None, False, {}, False
        self.results, self.images_off = [], False

    def _unpublished(self):
        """{repo: number of changed files} for this account's downloaded sites that have changes not on GitHub."""
        out = {}
        login = self.hub.login
        base = os.path.join(DATA, "sites", login) if login else ""
        if not base or not os.path.isdir(base):
            return out
        for repo in sorted(os.listdir(base)):
            d = os.path.join(base, repo)
            if not os.path.isdir(os.path.join(d, ".git")):
                continue
            code, st, _ = run(["git", "-C", d, "status", "--porcelain=v1"], timeout=60)
            n = sum(1 for line in st.splitlines() if line.strip() and not line.endswith("README.md")) if code == 0 else 0
            if n:
                out[repo] = n
        return out

    @staticmethod
    def _size(path):
        total = 0
        for root, _dirs, files in os.walk(path):
            for f in files:
                try:
                    total += os.path.getsize(os.path.join(root, f))
                except OSError:
                    pass
        return total

    def sign_out_info(self):
        login = self.hub.login if self.hub.sign_in_state() else ""
        mine = [os.path.join(DATA, "sites", login), os.path.join(DATA, "exports", login)] if login else []
        size = sum(self._size(p) for p in mine if os.path.isdir(p)) + (self._size(EXCHANGE) if os.path.isdir(EXCHANGE) else 0)
        return {"account": login, "unpublished": self._unpublished(), "size": _mb(size) if size else "",
                "passwords": sum(1 for k in (self.settings.get("locks") or {}) if login and k.startswith(login + "/"))}

    def _forget(self, login):
        """Delete what this account left on this computer: site copies, copies for Claude, saved passwords."""
        for p in (os.path.join(DATA, "sites", login), os.path.join(DATA, "exports", login), EXCHANGE):
            if login and os.path.isdir(p):
                rmtree(p)
        locks = self.settings.get("locks") or {}
        for k in [k for k in locks if k.startswith(login + "/")]:
            locks.pop(k)
        self.settings.pop("inbox", None)
        self.settings.pop("last", None)
        self.save_settings()

    def sign_out(self, forget=False):
        with self.lock:
            if self.job.get("running"):
                raise Problem("Wait until the current job has finished.")
            if not self.hub.sign_in_state():
                return {"account": ""}
            login = self.hub.login
            if FAKE:
                self.hub.signed_out = True
            else:
                code, out, err = run(["gh", "auth", "logout", "--hostname", "github.com", "--user", login], timeout=60)
                if code != 0 and "unknown flag" in (err + out):        # older GitHub CLI
                    code, out, err = run(["gh", "auth", "logout", "--hostname", "github.com"], timeout=60)
                msg = (err or out).strip()
                if code != 0 and "not logged" not in msg.lower():
                    if "GH_TOKEN" in msg or "GITHUB_TOKEN" in msg:
                        raise Problem("GitHub is signed in on this computer through a GH_TOKEN setting, so Site Publisher "
                                      "can't sign it out. Remove GH_TOKEN from Windows' environment variables, then open "
                                      "Site Publisher again.")
                    raise Problem("Could not sign out: %s" % (msg.splitlines()[-1] if msg else "the GitHub CLI did not answer."))
            self._close()
            if forget:
                self._forget(login)
            else:
                self.settings.pop("last", None)
                self.save_settings()
            self.hub.login, self.hub.user_id, self.hub.site_names, self.hub.served = "", "", None, {}
            self.notes = []
            return {"account": login}

    # --- delete a website ------------------------------------------------------------------
    # Deletes the repository on GitHub (the live site goes with it) after saving a zip of its files in
    # Documents\Site Publisher\Deleted websites, then forgets everything this computer kept for it.
    def _site_dir(self, repo):
        return os.path.join(DATA, "sites", self.hub.login, repo)

    def delete_info(self, repo=""):
        if not self.hub.sign_in_state():
            raise Problem("You are not signed in to GitHub.")
        repo = repo or self.repo
        if not repo:
            raise Problem("Choose a website first.")
        d = self._site_dir(repo)
        n = 0
        if os.path.isdir(os.path.join(d, ".git")):
            code, st, _ = run(["git", "-C", d, "status", "--porcelain=v1"], timeout=60)
            n = sum(1 for line in st.splitlines() if line.strip() and not line.endswith("README.md")) if code == 0 else 0
        served = self.hub.served.get(repo) or {}
        return {"repo": repo, "account": self.hub.login, "url": self.hub.default_url(repo) if repo != self.repo else (self.url or self.hub.default_url(repo)),
                "repoUrl": "https://github.com/%s/%s" % (self.hub.login, repo), "unpublished": n,
                "local": os.path.isdir(d), "locked": bool(served.get("salt") or served.get("missing")),
                "canDelete": self.hub.can_delete(), "backups": BACKUPS, "open": repo == self.repo}

    def delete_permission(self):
        """Ask GitHub to let this sign-in delete repositories: the same short-code window as signing in."""
        if FAKE:
            self.hub.no_delete = False
            return
        if not WIN:
            raise Problem("Run 'gh auth refresh -h github.com -s delete_repo' in a terminal, then press Check again.")
        subprocess.Popen(["cmd", "/c", "gh auth refresh --hostname github.com --scopes delete_repo & echo. & "
                          "echo You can close this window. & pause"], creationflags=NEW_CONSOLE)

    def _backup(self, repo):
        """Zip the website's files into BACKUPS. Uses this computer's copy (it has any unpublished changes);
        otherwise downloads the files from GitHub first. Returns (zip path, whether the files are locked)."""
        src, tmp, locked = self._site_dir(repo), "", False
        if not (os.path.isdir(os.path.join(src, ".git")) and
                run(["git", "-C", src, "rev-parse", "--verify", "--quiet", "HEAD"])[0] == 0):
            tmp = tempfile.mkdtemp(prefix="sp-backup-")
            src = os.path.join(tmp, repo)
            code, out, err = run(["git", "clone", "--quiet", "--depth", "1", "-c", "core.longpaths=true",
                                  self.hub.remote(repo), src], timeout=900)
            if code != 0:
                rmtree(tmp)
                raise Problem("Could not download %s from GitHub to save a copy: %s" % (repo, ((err or out).splitlines() or [""])[-1]))
            served = self.hub.served.get(repo) or {}
            locked = bool(served.get("salt") or served.get("missing"))
        os.makedirs(BACKUPS, exist_ok=True)
        zp = os.path.join(BACKUPS, "%s %s.zip" % (repo, time.strftime("%Y-%m-%d %H%M")))
        try:
            with zipfile.ZipFile(zp, "w", zipfile.ZIP_DEFLATED) as z:
                for root, dirs, files in os.walk(src):
                    dirs[:] = [x for x in dirs if x != ".git"]
                    for f in files:
                        full = os.path.join(root, f)
                        z.write(full, os.path.join(repo, os.path.relpath(full, src)))
        finally:
            if tmp:
                rmtree(tmp)
        return zp, locked

    def _forget_site(self, repo):
        """Everything this computer kept for one website: its copy, copies for Claude, password, settings."""
        login = self.hub.login
        for p in (self._site_dir(repo), os.path.join(DATA, "exports", login, repo),
                  os.path.join(EXCHANGE, "New pages", repo), os.path.join(EXCHANGE, "All pages", repo)):
            if os.path.isdir(p):
                rmtree(p)
        zp = os.path.join(EXCHANGE, "All pages", "%s - all pages.zip" % repo)
        if os.path.isfile(zp):
            os.remove(zp)
        (self.settings.get("locks") or {}).pop("%s/%s" % (login, repo), None)
        for key in ("instructions", "inbox"):
            (self.settings.get(key) or {}).pop(repo, None)
        if self.settings.get("last") == repo:
            self.settings.pop("last", None)
        self.save_settings()

    def delete_site(self, repo, typed, backup=True):
        with self.lock:
            if self.job.get("running"):
                raise Problem("Wait until the current job has finished.")
            if not self.hub.sign_in_state():
                raise Problem("You are not signed in to GitHub.")
            if not repo or typed.strip() != repo:
                raise Problem("Type the website's name exactly as shown to delete it.")
            if not self.hub.exists(repo):
                raise Problem("%s is not on GitHub any more." % repo)
            if self.hub.can_delete() is False:
                raise Problem("NEEDS_DELETE_SCOPE")
            saved, locked = ("", False)
            if backup:
                saved, locked = self._backup(repo)
            self.hub.delete_repo(repo)
            if repo == self.repo:
                self._close()
            self._forget_site(repo)
            self.hub.served.pop(repo, None)
            if self.hub.site_names is not None:
                self.hub.site_names = [n for n in self.hub.site_names if n != repo]
            self._last_backup = saved
            self.notes = [] if not self.repo else self.notes
            return {"repo": repo, "backup": saved, "locked": locked}

    @staticmethod
    def _desktop():
        if WIN:
            try:
                import ctypes
                buf = ctypes.create_unicode_buffer(260)
                if ctypes.windll.shell32.SHGetFolderPathW(None, 0x10, None, 0, buf) == 0:   # CSIDL_DESKTOPDIRECTORY
                    return buf.value
            except Exception:
                pass
        return os.path.join(os.path.expanduser("~"), "Desktop")

    def uninstall_info(self):
        app = os.path.dirname(HERE)
        shortcut = os.path.join(self._desktop(), "Site Publisher.lnk")
        signed = self.hub.sign_in_state() if self.hub.tools()["gh"] else False
        instr = sorted(n for n in os.listdir(INSTR_DIR) if n.lower().endswith((".md", ".txt"))) if os.path.isdir(INSTR_DIR) else []
        dev = os.path.isdir(os.path.join(app, ".git"))
        items = [{"what": "Site Publisher (this program)", "path": app, "size": _mb(self._size(app)),
                  "keep": dev, "why": "It is a Git checkout, so it is left in place." if dev else ""}]
        if os.path.isdir(DATA):
            items.append({"what": "Copies of your sites, settings and saved passwords", "path": DATA, "size": _mb(self._size(DATA))})
        if os.path.isdir(EXCHANGE):
            items.append({"what": "Copies made for Claude", "path": EXCHANGE, "size": _mb(self._size(EXCHANGE))})
        if os.path.isfile(shortcut):
            items.append({"what": "Desktop shortcut", "path": shortcut, "size": ""})
        docs = os.path.dirname(os.path.dirname(EXCHANGE))
        return {"items": items, "instructions": instr, "keepTo": os.path.join(docs, "Site Publisher instructions"),
                "account": self.hub.login if signed else "", "unpublished": self._unpublished() if signed else {},
                "windows": WIN}

    def uninstall(self, keep_instructions=True, sign_out=False):
        """Delete everything Site Publisher put on this computer. Returns what was done; the app then exits."""
        with self.lock:
            if self.job.get("running"):
                raise Problem("Wait until the current job has finished.")
            info = self.uninstall_info()
            done = {"kept": "", "signedOut": "", "left": []}
            if sign_out and info["account"]:
                done["signedOut"] = self.sign_out(False)["account"]
            if keep_instructions and info["instructions"]:
                dest = info["keepTo"]
                os.makedirs(dest, exist_ok=True)
                for n in info["instructions"]:
                    target = os.path.join(dest, n)
                    if os.path.exists(target) and not filecmp.cmp(os.path.join(INSTR_DIR, n), target, shallow=False):
                        base, ext = os.path.splitext(n)
                        target = os.path.join(dest, "%s (from Site Publisher)%s" % (base, ext))
                    shutil.copy2(os.path.join(INSTR_DIR, n), target)
                done["kept"] = dest
            self._close()
            for it in info["items"]:
                p = it["path"]
                if it.get("keep") or p == os.path.dirname(HERE):
                    continue
                try:
                    if os.path.isdir(p):
                        rmtree(p)
                    elif os.path.isfile(p):
                        os.remove(p)
                except OSError:
                    done["left"].append(p)
            parent = os.path.dirname(EXCHANGE)          # Documents\Site Publisher, if nothing else is in it
            try:
                if os.path.isdir(parent) and not os.listdir(parent):
                    os.rmdir(parent)
            except OSError:
                pass
            app = os.path.dirname(HERE)
            self._remove_app_later = None if info["items"][0].get("keep") else app
            done["app"] = "" if info["items"][0].get("keep") else app
            return done

    def remove_app_and_exit(self):
        """Called after the answer has gone back to the browser: delete the program folder, then stop."""
        app = getattr(self, "_remove_app_later", None)
        time.sleep(0.8)
        if app and os.path.isfile(os.path.join(app, "app", "server.py")):
            if WIN:
                # This program, and the black window that started it, are still using the folder, so a small
                # script in the temp folder waits until they have closed, deletes the folder, then deletes itself.
                script = os.path.join(tempfile.gettempdir(), "site-publisher-uninstall.cmd")
                with open(script, "w", encoding="mbcs", newline="") as f:
                    f.write('@echo off\r\ncd /d "%%TEMP%%"\r\n'
                            'for /l %%%%i in (1,1,40) do (\r\n'
                            '  rmdir /s /q "%s" 2>nul\r\n'
                            '  if not exist "%s" goto done\r\n'
                            '  timeout /t 1 /nobreak >nul\r\n'
                            ')\r\n:done\r\n(goto) 2>nul & del "%%~f0"\r\n' % (app, app))
                subprocess.Popen(["cmd", "/c", script], cwd=tempfile.gettempdir(), close_fds=True,
                                 creationflags=NO_WINDOW | 0x00000200)       # no window, own process group
            else:
                os.chdir(tempfile.gettempdir())
                rmtree(app)
        os._exit(0)

    # --- handing a page to Claude ---------------------------------------------------------
    def _exports_dir(self):
        d = os.path.join(DATA, "exports", self.hub.login or "me", self.repo)
        os.makedirs(d, exist_ok=True)
        return d

    def load_exports(self):
        self.exports = {}
        try:
            d = self._exports_dir()
            seen = {}
            for n in os.listdir(d):
                if n.endswith(".json") and not n.endswith(".table.json"):
                    p = os.path.join(d, n)
                    try:
                        with open(p, encoding="utf-8") as f:
                            m = json.load(f)
                        when = os.path.getmtime(p)
                    except (OSError, ValueError):
                        continue
                    if self.site._tab(m["file"]) and os.path.isfile(m["path"]) and when >= seen.get(m["file"], -1):
                        self.exports[m["file"]] = m          # newest copy of each page wins
                        seen[m["file"]] = when
        except Exception:
            pass

    @staticmethod
    def _sig(path):
        with open(path, "rb") as f:
            return hashlib.sha1(f.read()).hexdigest()

    def _save_export(self, m):
        with open(os.path.join(self._exports_dir(), m["id"] + ".json"), "w", encoding="utf-8") as f:
            json.dump(m, f)

    PAGE_ASK = ("Edit the attached page from my lecture-notes site: {name}\n\n"
                "It is a light copy. Markers like [[math 4 · x_i]] and [[image 3 · jpeg · 84 KB]] stand for typeset math, "
                "drawings and photos, so keep every marker exactly as written (moving or deleting one is fine). "
                "Keep the first comment line. When you are done, save the finished page over the same file, with the "
                "same name, in the attached folder.\n\nWhat I want changed: ")

    def _export(self, rel, folder, name=None):
        """Write a light copy of one page into folder and remember it. Returns (meta, copy bytes, full bytes)."""
        path = self._page_path(rel)
        text, _ = engine.read_text(path)
        ident = hashlib.sha1(("%s|%s|%s" % (self.repo, rel, time.time())).encode()).hexdigest()[:12]
        copy, table = engine.make_copy(text, ident)
        os.makedirs(folder, exist_ok=True)
        name = name or os.path.basename(rel)
        out = os.path.join(folder, name)
        with open(out, "w", encoding="utf-8", newline="") as f:
            f.write(copy)
        d = self._exports_dir()
        olds = [self.exports[rel]] if rel in self.exports else []
        for n in os.listdir(d):                       # older copies of this page this session did not know about
            if n.endswith(".json") and not n.endswith(".table.json"):
                try:
                    with open(os.path.join(d, n), encoding="utf-8") as f:
                        m = json.load(f)
                    if m.get("file") == rel:
                        olds.append(m)
                except (OSError, ValueError):
                    pass
        for old in olds:
            for p in (old.get("table"), os.path.join(d, old["id"] + ".json")):
                try:
                    os.remove(p)
                except (OSError, TypeError):
                    pass
        tpath = os.path.join(d, ident + ".table.json")
        with open(tpath, "w", encoding="utf-8") as f:
            json.dump(table, f)
        m = {"id": ident, "file": rel, "name": name, "path": out, "table": tpath, "sig": self._sig(out)}
        self._save_export(m)
        self.exports[rel] = m
        return m, len(copy.encode("utf-8")), len(text.encode("utf-8"))

    def to_claude(self, rel):
        with self.lock:
            m, small, full = self._export(rel, EXCHANGE)
            ask = self.PAGE_ASK.format(name=m["name"])
            ix = self.site.index_tab()
            if ix and ix["file"] == rel and "What I want" in ask:
                at = ask.rindex("What I want")
                ask = ask[:at] + "This is the index page. " + self.SEARCH_RULE + "\n\n" + ask[at:]
            return {"file": rel, "name": m["name"], "path": m["path"], "folder": EXCHANGE, "ask": ask,
                    "copyBytes": small, "fullBytes": full}

    # --- handing every page to Claude at once ----------------------------------------------
    ALL_ASK = ("Attached are all {n} pages of my \"{title}\" lecture-notes site, plus a list of them in tab order "
               "(\"{listname}\").\n\n"
               "They are light copies. Markers like [[math 4 · x_i]] and [[image 3 · jpeg · 84 KB]] stand for typeset "
               "math, drawings and photos, so keep every marker exactly as written (moving or deleting one is fine). "
               "Keep the first comment line of each page.\n\n"
               "If you change a page, save it over the same file, with the same name, in the attached folder. My Site "
               "Publisher app picks up each changed page and shows me a before-and-after preview. Leave the pages you "
               "do not change as they are, and do not make new copies under other names.\n\n"
               "What I want: ")
    ALL_LIST = "Pages on the site.txt"
    LINK_MAX = 30000          # Windows passes the link on a command line, which tops out near 32,000 characters

    def all_dir(self):
        return os.path.join(EXCHANGE, "All pages", self.repo)

    def all_zip(self):
        return os.path.join(EXCHANGE, "All pages", "%s - all pages.zip" % self.repo)

    def all_to_claude(self, files=None):
        """Light copies of every page (or the pages in files) in one folder and one zip, ready to hand to Claude."""
        self.need()
        with self.lock:
            s = self.site
            tabs = [t for t in s.tabs if os.path.isfile(s.path(t["file"]))]
            if files is not None:
                want = {f.lower() for f in files}
                tabs = [t for t in tabs if t["file"].lower() in want]
            if not tabs:
                raise Problem("There are no pages to send yet.")
            waiting = self.claude_ready()
            if waiting:
                labels = [t["label"] for t in s.tabs if t["file"] in waiting]
                raise Problem("Claude already saved %s of %s. Press Preview it (or Ignore) on %s first, "
                              "so nothing gets overwritten." % (
                                  "a new version" if len(waiting) == 1 else "new versions",
                                  ", ".join("“%s”" % x for x in labels[:3]) + (" and more" if len(labels) > 3 else ""),
                                  "that notice" if len(waiting) == 1 else "those notices"))
            d = self.all_dir()
            os.makedirs(d, exist_ok=True)
            for n in os.listdir(d):                       # copies of pages that are no longer on the site
                p = os.path.join(d, n)
                if os.path.isfile(p) and n.lower().endswith((".html", ".htm", ".txt")):
                    try:
                        os.remove(p)
                    except OSError:
                        pass
            cards = s.cards()
            used, attach, rows, small, full = set(), [], [], 0, 0
            for i, t in enumerate(tabs, 1):
                base = os.path.basename(t["file"])
                name, k = base, 2
                while name.lower() in used:               # two pages with the same file name in different folders
                    stem, ext = os.path.splitext(base)
                    name, k = "%s-%d%s" % (stem, k, ext), k + 1
                used.add(name.lower())
                m, a, b = self._export(t["file"], d, name)
                small, full = small + a, full + b
                attach.append(m["path"])
                c = cards.get(base.lower())
                what = "Index page" if t.get("isIndex") or (s.index_tab() or {}).get("file") == t["file"] else \
                    (" · ".join(x for x in (c.num, c.title) if x) if c is not None else "")
                rows.append("%d. %s | %s | %s" % (i, t["label"], what or "-", name))
            listing = os.path.join(d, self.ALL_LIST)
            with open(listing, "w", encoding="utf-8") as f:
                f.write("Pages on \"%s\", in tab order (number. tab | card | file name):\n\n%s\n" % (s.title, "\n".join(rows)))
            attach.append(listing)
            zp = self.all_zip()
            tmp = zp + ".part"
            import zipfile
            with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as z:
                for p in attach:
                    z.write(p, os.path.basename(p))
            os.replace(tmp, zp)
            ask = self.ALL_ASK.format(n=len(tabs), title=s.title, listname=self.ALL_LIST)
            if files is not None and len(tabs) < sum(1 for t in s.tabs if os.path.isfile(s.path(t["file"]))):
                ask = ask.replace("Attached are all %d pages" % len(tabs),
                                  "Attached are %d of the pages" % len(tabs) if len(tabs) != 1 else "Attached is one page", 1)
            files = "".join("&file=" + quote(p, safe="") for p in attach)
            link = "claude://cowork/new?q=%s&folder=%s" % (quote(ask, safe=""), quote(d, safe=""))
            if len(link) + len(files) <= self.LINK_MAX:
                link += files
                folder_only = False
            else:                                          # too many to list: the folder alone carries them
                ask = ask.replace("Attached are all", "The attached folder holds all", 1)
                link = "claude://cowork/new?q=%s&folder=%s" % (quote(ask, safe=""), quote(d, safe=""))
                folder_only = True
            self._all_link = link
            self._all_ask = ask
            self.say(("Made light copies of all %d pages for Claude." if files is None else
                      "Made light copies of %d page%s for Claude.") % ((len(tabs),) if files is None else
                                                                     (len(tabs), "" if len(tabs) == 1 else "s")))
            return {"count": len(tabs), "some": files is not None, "folder": d, "zip": zp, "ask": ask, "folderOnly": folder_only,
                    "copyBytes": small, "fullBytes": full, "zipBytes": os.path.getsize(zp),
                    "files": [os.path.basename(p) for p in attach]}

    def claude_ready(self):
        """Pages whose light copy was changed (or saved under another name) since it was handed over."""
        out = []
        if not self.exports:
            return out
        by_id = {m["id"]: m for m in self.exports.values()}
        known = {os.path.normcase(m["path"]) for m in self.exports.values()}
        heads = self.__dict__.setdefault("_heads", {})
        paths = []
        for folder in sorted({EXCHANGE} | {os.path.dirname(m["path"]) for m in self.exports.values()}):
            try:
                paths += [os.path.join(folder, n) for n in os.listdir(folder) if n.lower().endswith((".html", ".htm"))][:200]
            except OSError:
                pass
        for p in paths:                      # a copy Claude saved under a new name still carries its id
            if os.path.normcase(p) in known:
                continue
            try:
                st = os.stat(p)
                key = (p, st.st_mtime_ns, st.st_size)
                if key not in heads:
                    with open(p, "rb") as f:
                        ident, _ = engine.read_copy(f.read(1500).decode("utf-8", "replace"))
                    heads[key] = ident
                m = by_id.get(heads[key])
                if m is not None and m.get("done", {}).get(p) != "%d-%d" % (st.st_mtime_ns, st.st_size):
                    if not m.get("alt") or os.stat(m["alt"]).st_mtime_ns < st.st_mtime_ns:
                        m["alt"] = p
            except OSError:
                pass
        for rel, m in list(self.exports.items()):
            try:
                if m.get("alt") and os.path.isfile(m["alt"]):
                    out.append(rel)
                    continue
                st = os.stat(m["path"])
                key = "%d-%d" % (st.st_mtime_ns, st.st_size)
                if m.get("seen") != key:
                    m["seen"] = key
                    m["now"] = self._sig(m["path"])
                if m.get("now") and m["now"] != m["sig"]:
                    out.append(rel)
            except OSError:
                pass
        return out

    def _settle(self, m):
        """Mark whatever Claude saved as dealt with, so the notice goes away."""
        alt = m.pop("alt", None)
        if alt and os.path.isfile(alt):
            st = os.stat(alt)
            m.setdefault("done", {})[alt] = "%d-%d" % (st.st_mtime_ns, st.st_size)
        if os.path.isfile(m["path"]):
            m["sig"] = m["now"] = self._sig(m["path"])
        self._save_export({k: v for k, v in m.items() if k not in ("seen", "now")})

    def claude_take(self, rel):
        """Bring Claude's edited copy in as a replacement, for review."""
        with self.lock:
            m = self.exports.get(rel)
            src = m and (m.get("alt") if m.get("alt") and os.path.isfile(m["alt"]) else m["path"])
            if not m or not os.path.isfile(src):
                raise Problem("There is no copy of that page waiting.")
            with open(src, "rb") as f:
                data = f.read()
            res = self.import_files([(m["name"], data)], target=rel, source="claude")
            self._settle(m)
            return res

    def claude_ignore(self, rel):
        m = self.exports.get(rel)
        if m:
            self._settle(m)

    def open_claude(self, kind, rel="", q=""):
        """Open the Claude desktop app with a link. Returns {"link", "opened"}."""
        if kind in ("new", "newchat"):
            link = getattr(self, "_new_link" if kind == "new" else "_new_chat", "")
            if not link:
                raise Problem("Press the button again.")
        elif kind in ("md", "mdchat"):
            link = getattr(self, "_md_link" if kind == "md" else "_md_chat", "")
            if not link:
                raise Problem("Press the button again.")
        elif kind in ("all", "allchat"):
            if kind == "all":
                link = getattr(self, "_all_link", "")
            else:
                ask = getattr(self, "_all_ask", "")
                link = "claude://claude.ai/new?q=%s" % quote(ask, safe="") if ask else ""
            if not link:
                raise Problem("Press Send all pages to Claude again.")
        elif kind == "task":
            m = self.exports.get(rel)
            if not m:
                raise Problem("Make the copy for Claude first.")
            link = "claude://cowork/new?q=%s&folder=%s&file=%s" % (
                quote(self.PAGE_ASK.format(name=m["name"]), safe=""), quote(EXCHANGE, safe=""), quote(m["path"], safe=""))
        else:
            link = "claude://claude.ai/new?q=%s" % quote(q[:12000], safe="")
        opened = False
        if WIN:
            try:
                os.startfile(link)
                opened = True
            except OSError:
                raise Problem("Could not open the Claude app. Is Claude for Windows installed on this computer?")
        return {"link": link, "opened": opened}

    def reveal(self, rel):
        if rel == "@backup":
            zp = getattr(self, "_last_backup", "")
            if WIN:
                subprocess.Popen(["explorer", "/select,", zp] if zp and os.path.isfile(zp) else ["explorer", BACKUPS])
            return {"path": zp or BACKUPS}
        if rel == "@md":
            d = self.md_dir()
            os.makedirs(d, exist_ok=True)
            if WIN:
                subprocess.Popen(["explorer", d])
            return {"path": d}
        if rel == "@inbox":
            d = self.inbox_dir()
            os.makedirs(d, exist_ok=True)
            if WIN:
                subprocess.Popen(["explorer", d])
            return {"path": d}
        if rel == "@all":
            zp = self.all_zip()
            if not os.path.isfile(zp):
                raise Problem("Press Send all pages to Claude first.")
            if WIN:
                subprocess.Popen(["explorer", "/select,", zp])
            return {"path": zp}
        m = self.exports.get(rel)
        if not m:
            raise Problem("Make the copy for Claude first.")
        if WIN:
            subprocess.Popen(["explorer", "/select,", m["path"]])
        return {"path": m["path"]}

    # --- code editor ---------------------------------------------------------------------
    def _rev(self, path):
        st = os.stat(path)
        return "%d-%d" % (st.st_mtime_ns, st.st_size)

    def _page_path(self, rel):
        self.need()
        if self.site._tab(rel) is None:
            raise Problem("That page is not on the site.")
        return self.site.path(rel)

    def page_source(self, rel, fold):
        with self.lock:
            path = self._page_path(rel)
            text, _ = engine.read_text(path)
            fold = fold if fold in ("all", "images", "none") else "all"
            folded, table = engine.fold_source(text, fold) if fold != "none" else (text, {"image": [], "svg": []})
            if fold != "none":
                full, info = engine.unfold_source(folded, table)
                if full != text or info["unknown"]:
                    # never risk a page: if folding would not put it back exactly, show it whole
                    folded, table, fold = text, {"image": [], "svg": []}, "none"
            _, tracked, _ = self.git("ls-files", "--", rel, check=False)
            return {"file": rel, "text": folded.replace("\r\n", "\n"), "rev": self._rev(path), "fold": fold,
                    "images": len(table["image"]), "svgs": len(table["svg"]), "bytes": len(text),
                    "canRevert": bool(tracked.strip())}

    def save_source(self, rel, text, rev, fold):
        with self.lock:
            path = self._page_path(rel)
            if rev != self._rev(path):
                raise Problem("This page was changed after you opened its code (for example a new version was "
                              "dropped in). Copy what you need, go back, and open the code again.")
            warnings = []
            if fold != "none":
                old, _ = engine.read_text(path)
                _, table = engine.fold_source(old, fold)
                text, info = engine.unfold_source(text, table)
                gone = info["images"] + info["svgs"]
                if gone:
                    warnings.append("%d folded part%s (pictures, drawings or math) %s no longer in the page."
                                    % (gone, "" if gone == 1 else "s", "is" if gone == 1 else "are"))
                if info["unknown"]:
                    warnings.append("%d marker%s did not match a folded part and %s left as plain text."
                                    % (info["unknown"], "" if info["unknown"] == 1 else "s",
                                       "was" if info["unknown"] == 1 else "were"))
            if not text.strip():
                raise Problem("The page would be empty, so it was not saved.")
            n = len(re.findall(r"(?i)</head\s*>", text))
            if n != 1:
                warnings.append("The page now has %d </head> tags. It needs exactly one for the zoom to work." % n)
            card = self.site.save_source(rel, text)
            self.changed()
            if card == "rebuilt":
                warnings.append("Its index card was rebuilt to match the page.")
            elif card == "labels":
                warnings.append("The labels on its index card were refreshed.")
            return {"rev": self._rev(path), "warnings": warnings}

    # --- inspect: one element at a time ----------------------------------------------------
    def _spans(self, path):
        """(text, element spans) for a page, remembered until the file changes."""
        rev = self._rev(path)
        cache = self.__dict__.setdefault("_span_cache", {})
        hit = cache.get(path)
        if hit and hit[0] == rev:
            return hit[1], hit[2]
        text, _ = engine.read_text(path)
        spans = element_spans(text)
        if len(cache) > 6:
            cache.clear()
        cache[path] = (rev, text, spans)
        return text, spans

    def element(self, rel, at, fold="all", code_fold=""):
        with self.lock:
            path = self._page_path(rel)
            text, spans = self._spans(path)
            try:
                s, e = [int(x) for x in str(at).split("-")]
            except ValueError:
                raise Problem("Click the element again.")
            hit = next((x for x in spans if x[0] == s and x[1] == e), None)
            if hit is None:
                raise Problem("The page changed since the preview was shown. Click the element again.")
            snippet = text[s:e]
            fold = fold if fold in ("all", "images", "none") else "all"
            folded, table = snippet, {"image": [], "svg": []}
            if fold != "none":
                folded, table = engine.fold_source(snippet, fold)
                full, info = engine.unfold_source(folded, table)
                if full != snippet or info["unknown"]:
                    folded, table, fold = snippet, {"image": [], "svg": []}, "none"
            out = {"file": rel, "at": "%d-%d" % (s, e), "start": s, "end": e, "tag": hit[2],
                   "label": element_label(hit[2], hit[3]), "text": folded.replace("\r\n", "\n"), "fold": fold,
                   "rev": self._rev(path), "images": len(table["image"]), "svgs": len(table["svg"]),
                   "bytes": len(snippet),
                   "crumbs": [{"at": "%d-%d" % (x[0], x[1]), "label": element_label(x[2], x[3])}
                              for x in spans if x[0] <= s and e <= x[1]]}
            if code_fold:                          # where it sits in the full-page code editor
                def f(t):
                    return (t if code_fold == "none" else engine.fold_source(t, code_fold)[0]).replace("\r\n", "\n")
                out["codeStart"] = len(f(text[:s]))
                out["codeEnd"] = len(f(text[:e]))
            return out

    def save_element(self, rel, start, end, rev, text, fold):
        with self.lock:
            path = self._page_path(rel)
            if rev != self._rev(path):
                raise Problem("This page was changed after you picked the element (for example in the code editor, "
                              "or a new version was dropped in). Copy what you need, then click the element again.")
            old, _ = engine.read_text(path)
            start, end = int(start), int(end)
            if not 0 <= start <= end <= len(old):
                raise Problem("Click the element again.")
            warnings = []
            if fold != "none":
                _, table = engine.fold_source(old[start:end], fold)
                text, info = engine.unfold_source(text, table)
                gone = info["images"] + info["svgs"]
                if gone:
                    warnings.append("%d folded part%s (pictures, drawings or math) %s no longer in the page."
                                    % (gone, "" if gone == 1 else "s", "is" if gone == 1 else "are"))
                if info["unknown"]:
                    warnings.append("%d marker%s did not match a folded part and %s left as plain text."
                                    % (info["unknown"], "" if info["unknown"] == 1 else "s",
                                       "was" if info["unknown"] == 1 else "were"))

            def norm(t):                          # what Site.save_source does to line endings
                t = t.replace("\r\n", "\n")
                return t.replace("\n", "\r\n") if "\r\n" in old else t
            res = self.save_source(rel, old[:start] + text + old[end:], rev, "none")
            self.__dict__.get("_span_cache", {}).pop(path, None)
            lead = len(text) - len(text.lstrip())
            body = text.strip()
            new_start = len(norm(old[:start] + text[:lead]))
            new_end = new_start + len(norm(body))
            _, spans = self._spans(path)
            cand = [x for x in spans if x[0] == new_start]
            best = next((x for x in cand if x[1] == new_end), None)      # still exactly one element
            return {"rev": res["rev"], "at": ("%d-%d" % best[:2]) if best else "", "start": new_start,
                    "warnings": warnings + res["warnings"]}

    def revert_source(self, rel):
        with self.lock:
            self._page_path(rel)
            _, tracked, _ = self.git("ls-files", "--", rel, check=False)
            if not tracked.strip():
                raise Problem("This page has not been published yet, so there is no earlier version to go back to.")
            self.git("checkout", "HEAD", "--", rel)
            self.changed()
            self.say("Put back the published version of '%s'." % os.path.basename(rel))

    def discard(self):
        self.need()
        with self.lock:
            if self.is_new:
                raise Problem("This website has not been published yet, so there is nothing to go back to.")
            self.review = None
            self.git("reset", "--quiet", "--hard", "HEAD")
            self.git("clean", "-fdq")
            self.site = engine.Site(self.dir, self.repo)
            self.site.url = self.site.url or self.url
            self.results = []
            self.say("Threw away the changes that were not published.")

    def undo(self):
        self.need()
        with self.lock:
            if not self.can_undo():
                raise Problem("There is nothing to undo.")
            if self.locked and not self.lock_known:
                raise Problem(NEED_PASSWORD_TEXT)
            self.git("revert", "--no-edit", "HEAD")
            self.git("commit", "--amend", "-q", "-m", "Undo last publish")
            if self.locked:
                try:
                    self._push_sealed(*self._current_key())
                except Problem as e:
                    self.git("reset", "--quiet", "--hard", "origin/" + self.branch, check=False)
                    raise Problem("Could not upload the undo: %s" % e)
            else:
                c, out, err = self.git("push", "-q", "origin", self.branch, check=False, timeout=1200)
                if c != 0:
                    self.git("reset", "--quiet", "--hard", "origin/" + self.branch, check=False)
                    raise Problem("Could not upload the undo: %s" % ((err or out).splitlines()[-1] if (err or out) else ""))
            self.site = engine.Site(self.dir, self.repo)
            self.site.url = self.site.url or self.url
            if self.served_on():
                if not self.locked or self.lock_known:
                    self._served_copy("HEAD")
                else:
                    self.say("The undo is on GitHub, but the live site still shows the newer version: this computer "
                             "does not know the site's password. Press Password and type it, then publish.", "warn")
            self.say("Undid the last publish. The site goes back within a minute.", "good")


APP = App()

# ----------------------------------------------------------------------------
# Web server
# ----------------------------------------------------------------------------

INJECT = r"""<script>(function(){
var q=new URLSearchParams(location.search), hot=[];
try{hot=JSON.parse(decodeURIComponent(location.hash.slice(1))||'[]')}catch(e){}
var st=document.createElement('style');
st.textContent='a[data-sp-new]{outline:3px solid #2f9e6b!important;outline-offset:3px}a[data-sp-card]{cursor:pointer}a[data-sp-card]:hover{outline:3px solid #2f5fd0!important;outline-offset:3px}';
document.head.appendChild(st);
var first=null;
document.querySelectorAll('a[href]').forEach(function(a){
  var h=a.getAttribute('href')||''; if(!/\.html?$/i.test(h)||/^[a-z]+:|\//i.test(h)) return;
  var name=decodeURIComponent(h); a.setAttribute('data-sp-card','1'); a.title='Click to edit this card';
  if(hot.indexOf(name)>=0){a.setAttribute('data-sp-new','1'); if(!first) first=a;}
  a.addEventListener('click',function(e){e.preventDefault(); parent.postMessage({sp:'card',name:name},'*');});
});
var key='sp-scroll:'+location.pathname;
if(first && q.get('focus')){first.scrollIntoView({block:'center'});}
else{var y=+sessionStorage.getItem(key)||0; if(y) scrollTo({top:y,left:0,behavior:'instant'});}
addEventListener('scroll',function(){sessionStorage.setItem(key,scrollY)},{passive:true});
})();</script>"""


# ----------------------------------------------------------------------------
# Inspect: hover over the preview, click an element, edit its HTML
# The preview tags every element in <body> with data-sp-at="start-end": where it
# sits in the page's source. Clicking one hands those numbers to the app, which
# cuts exactly that piece out of the file, and puts the edit back in its place.
# ----------------------------------------------------------------------------

from html.parser import HTMLParser  # noqa: E402

_VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}
_AUTO = {"li": {"li"}, "dt": {"dt", "dd"}, "dd": {"dt", "dd"}, "tr": {"tr", "td", "th"}, "td": {"td", "th"},
         "th": {"td", "th"}, "option": {"option"}, "thead": {"tbody", "tfoot"}, "tbody": {"thead", "tbody", "tfoot"},
         "tfoot": {"thead", "tbody"}}
_P_ENDS = {"address", "article", "aside", "blockquote", "details", "div", "dl", "fieldset", "figcaption", "figure",
           "footer", "form", "h1", "h2", "h3", "h4", "h5", "h6", "header", "hr", "main", "nav", "ol", "p", "pre",
           "section", "table", "ul"}
_HIDDEN = {"script", "style", "template", "noscript", "meta", "link", "title", "base", "head", "html"}


class _Spans(HTMLParser):
    """Every element's [start, end) in the source, as the browser would nest them (near enough)."""

    def __init__(self, text):
        super().__init__(convert_charrefs=False)
        self.text = text
        self.lines = [0] + [m.end() for m in re.finditer("\n", text)]
        self.stack, self.out = [], []

    def _pos(self):
        line, col = self.getpos()
        return self.lines[line - 1] + col

    def _close(self, at):
        s, tag, attrs = self.stack.pop()
        self.out.append((s, at, tag, attrs))

    def handle_starttag(self, tag, attrs):
        s = self._pos()
        while self.stack:
            top = self.stack[-1][1]
            if top in _AUTO.get(tag, ()) or (top == "p" and tag in _P_ENDS):
                self._close(s)
            else:
                break
        if tag in _VOID:
            self.out.append((s, s + len(self.get_starttag_text() or ""), tag, attrs))
        else:
            self.stack.append((s, tag, attrs))

    def handle_startendtag(self, tag, attrs):
        s = self._pos()
        self.out.append((s, s + len(self.get_starttag_text() or ""), tag, attrs))

    def handle_endtag(self, tag):
        s = self._pos()
        if not any(x[1] == tag for x in self.stack):
            return
        e = self.text.find(">", s)
        e = len(self.text) if e < 0 else e + 1
        while self.stack:
            if self.stack[-1][1] == tag:
                x = self.stack.pop()
                self.out.append((x[0], e, tag, x[2]))
                break
            self._close(s)

    def finish(self):
        self.close()
        while self.stack:
            self._close(len(self.text))
        return self.out


def _blank_svgs(text):
    """Same text, with the inside of every outermost <svg> turned to spaces (newlines kept), so it parses fast
    and its parts are not offered one by one: a formula or drawing is picked as a whole."""
    skip = [(m.start(), m.end()) for m in re.finditer(r"(?is)<(script|style)\b.*?</\1\s*>", text)]
    out, pos, depth, inner, si = [], 0, 0, 0, 0
    for m in re.finditer(r"(?i)<svg\b[^>]*>|</svg\s*>", text):
        while si < len(skip) and skip[si][1] <= m.start():
            si += 1
        if si < len(skip) and skip[si][0] <= m.start():
            continue
        if m.group(0)[1] != "/":
            if depth == 0:
                inner = m.end()
            depth += 1
        elif depth > 0:
            depth -= 1
            if depth == 0:
                out += [text[pos:inner], re.sub(r"[^\n]", " ", text[inner:m.start()])]
                pos = m.start()
    out.append(text[pos:])
    return "".join(out)


def element_spans(text):
    """[(start, end, tag, attrs)] for the elements in <body> that can be picked, sorted by start."""
    p = _Spans(_blank_svgs(text))
    try:
        p.feed(p.text)
        spans = p.finish()
    except Exception:
        spans = p.out
    body = next((x for x in spans if x[2] == "body"), None)
    head = next((x for x in spans if x[2] == "head"), None)
    keep = []
    for x in spans:
        if x[2] in _HIDDEN or x[1] <= x[0]:
            continue
        if body and not (x[0] >= body[0] and x[1] <= body[1]):
            continue
        if not body and head and x[0] >= head[0] and x[1] <= head[1]:
            continue
        keep.append(x)
    hidden = [(x[0], x[1]) for x in spans if x[2] in ("script", "style", "template", "noscript")]
    keep = [x for x in keep if not any(a < x[0] and x[1] <= b for a, b in hidden)]
    keep.sort(key=lambda x: (x[0], -x[1]))
    return keep


def element_label(tag, attrs):
    a = dict(attrs)
    s = tag
    if a.get("id"):
        s += "#" + a["id"]
    cls = (a.get("class") or "").split()
    if cls:
        s += "." + ".".join(cls[:2])
    return s


def annotate(text, spans):
    """The page with data-sp-at="start-end" written into each element's opening tag."""
    parts, pos = [], 0
    for s, e, tag, _ in spans:
        m = re.match(r"<[^\s/>]+", text[s:s + 200])
        if not m or s < pos:
            continue
        at = s + m.end()
        parts += [text[pos:at], ' data-sp-at="%d-%d"' % (s, e)]
        pos = at
    parts.append(text[pos:])
    return "".join(parts)


INSPECT = r"""<script>(function(){
if(window.__spInspect) return; window.__spInspect=1;
var Z=2147483640, hov=null, sel=null, first=true;
function mk(css){var d=document.createElement('div');d.setAttribute('data-sp-ui','1');d.style.cssText='position:fixed;pointer-events:none;display:none;box-sizing:border-box;'+css;document.documentElement.appendChild(d);return d;}
var hb=mk('z-index:'+Z+';background:rgba(47,111,237,.13);outline:1.5px solid #2f6fed;outline-offset:-1px');
var sb=mk('z-index:'+(Z+1)+';outline:2px solid #e8590c;outline-offset:-1px;background:rgba(232,89,12,.06)');
var tg=mk('z-index:'+(Z+2)+';background:#1d2127;color:#fff;font:12px/1.45 ui-monospace,Menlo,Consolas,monospace;padding:2px 7px;border-radius:5px;white-space:nowrap;max-width:90vw;overflow:hidden;text-overflow:ellipsis');
var st=document.createElement('style');st.textContent='html,html *{cursor:default!important}';document.head.appendChild(st);
function pick(el){
  while(el&&el.nodeType!==1) el=el.parentNode;
  for(var e=el;e&&e.nodeType===1;e=e.parentNode){ if(e.getAttribute&&e.getAttribute('data-sp-at')) return e; }
  return null;
}
function name(e){var s=e.tagName.toLowerCase();if(e.id)s+='#'+e.id;var c=(typeof e.className==='string'?e.className:(e.getAttribute('class')||'')).trim().split(/\s+/).filter(Boolean).slice(0,2);if(c.length)s+='.'+c.join('.');return s;}
function put(b,e){if(!e||!e.isConnected){b.style.display='none';return null;}var r=e.getBoundingClientRect();b.style.display='block';b.style.left=r.left+'px';b.style.top=r.top+'px';b.style.width=Math.max(r.width,2)+'px';b.style.height=Math.max(r.height,2)+'px';return r;}
function draw(){
  var r=put(hb,hov); put(sb,sel);
  if(!r){tg.style.display='none';return;}
  tg.textContent=name(hov)+'  '+Math.round(r.width)+' × '+Math.round(r.height);
  tg.style.display='block';
  var y=r.top-24; if(y<2) y=Math.min(r.bottom+4, innerHeight-24);
  tg.style.top=y+'px'; tg.style.left=Math.max(2,Math.min(r.left, innerWidth-tg.offsetWidth-4))+'px';
}
function choose(e,tell){
  sel=e; draw();
  if(tell&&e) parent.postMessage({sp:'inspect',at:e.getAttribute('data-sp-at')},'*');
}
document.addEventListener('mousemove',function(ev){var e=pick(ev.target);if(e!==hov){hov=e;draw();}},true);
document.addEventListener('mouseleave',function(){hov=null;draw();});
['mousedown','mouseup','pointerdown','pointerup','dblclick','auxclick','contextmenu','submit','touchstart'].forEach(function(t){
  document.addEventListener(t,function(ev){if(ev.target&&ev.target.closest&&ev.target.closest('[data-sp-ui]'))return;ev.preventDefault();ev.stopPropagation();},true);
});
document.addEventListener('click',function(ev){ev.preventDefault();ev.stopPropagation();var e=pick(ev.target);if(e)choose(e,true);},true);
document.addEventListener('keydown',function(ev){if(ev.key==='Escape')parent.postMessage({sp:'inspect-esc'},'*');},true);
addEventListener('scroll',draw,true); addEventListener('resize',draw);
addEventListener('message',function(ev){
  var d=ev.data||{};
  if(d.sp==='select'){
    var e=null, all=document.querySelectorAll('[data-sp-at]');
    for(var i=0;i<all.length;i++){var a=all[i].getAttribute('data-sp-at');if(d.at?a===d.at:a.split('-')[0]===String(d.start)){e=all[i];break;}}
    sel=e; draw();
    if(e){var r=e.getBoundingClientRect();if(r.bottom<0||r.top>innerHeight)e.scrollIntoView({block:'center'});}
  } else if(d.sp==='unselect'){sel=null;draw();}
});
var k='sp-scroll:'+location.pathname, y=+sessionStorage.getItem(k)||0;
if(y){var n=0,t=setInterval(function(){scrollTo({top:y,left:0,behavior:'instant'});if(++n>8||Math.abs(scrollY-y)<4)clearInterval(t)},60);}
addEventListener('scroll',function(){sessionStorage.setItem(k,scrollY)},{passive:true});
parent.postMessage({sp:'inspect-ready'},'*');
})();</script>"""


KEEP = r"""<script>(function(){var k='sp-scroll:'+location.pathname;
if(!location.hash){var y=+sessionStorage.getItem(k)||0;if(y){var n=0,t=setInterval(function(){scrollTo({top:y,left:0,behavior:'instant'});if(++n>8||Math.abs(scrollY-y)<4)clearInterval(t)},60)}}
addEventListener('scroll',function(){sessionStorage.setItem(k,scrollY)},{passive:true});})();</script>"""


NEWPAGE = ("<!doctype html><meta charset=utf-8><body style=\"font:17px system-ui;display:grid;place-items:center;"
           "height:90vh;margin:0;color:#5f6675;background:#f6f4ef\"><p>This page is new. There was nothing here before.</p>")


class Handler(BaseHTTPRequestHandler):
    server_version = "SitePublisher"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    def send(self, code, body, ctype="application/json; charset=utf-8"):
        if isinstance(body, (dict, list)):
            body = json.dumps(body).encode("utf-8")
        elif isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionError):
            pass

    def local(self):
        host = (self.headers.get("Host") or "").lower()
        return host in ("127.0.0.1:%d" % self.server.server_port, "localhost:%d" % self.server.server_port)

    def body(self):
        n = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(n) if n else b""

    # ---- GET ----
    def do_GET(self):
        if not self.local():
            return self.send(403, {"error": "Not allowed."})
        u = urlparse(self.path)
        try:
            if u.path == "/":
                with open(os.path.join(HERE, "ui.html"), "rb") as f:
                    return self.send(200, f.read(), "text/html; charset=utf-8")
            if u.path == "/api/ping":
                return self.send(200, {"app": "SitePublisher", "version": engine.VERSION})
            if u.path == "/api/state":
                return self.send(200, APP.state())
            if u.path == "/api/job":
                return self.send(200, APP.job)
            if u.path == "/api/claude/ready":
                return self.send(200, {"ready": APP.claude_ready() if APP.site else [],
                                       "inbox": [os.path.basename(p) for p, _ in APP.inbox_ready()],
                                       "md": [os.path.basename(p) for p, _ in APP.md_ready()]})
            if u.path == "/api/newpage":
                return self.send(200, APP.new_page_info())
            if u.path == "/api/source":
                q = parse_qs(u.query)
                return self.send(200, APP.page_source(q.get("file", [""])[0], q.get("fold", ["all"])[0]))
            if u.path == "/api/element":
                q = parse_qs(u.query)
                return self.send(200, APP.element(q.get("file", [""])[0], q.get("at", [""])[0],
                                                  q.get("fold", ["all"])[0], q.get("code", [""])[0]))
            if u.path in ("/vendor/codemirror.js", "/vendor/codemirror.css"):
                with open(os.path.join(HERE, "vendor", os.path.basename(u.path)), "rb") as f:
                    return self.send(200, f.read(), "text/css; charset=utf-8" if u.path.endswith(".css")
                                     else "application/javascript; charset=utf-8")
            if u.path == "/api/suggest":
                APP.need()
                rel = parse_qs(u.query).get("file", [""])[0]
                with APP.lock:
                    return self.send(200, APP.site.suggest(rel))
            return self.send(404, {"error": "Not found."})
        except Problem as e:
            return self.send(400, {"error": str(e)})
        except Exception as e:
            traceback.print_exc()
            return self.send(500, {"error": "Something went wrong: %s" % e})

    # ---- POST ----
    def do_POST(self):
        if not self.local() or self.headers.get("X-SP") != "1":
            self.body()
            return self.send(403, {"error": "Not allowed."})
        u = urlparse(self.path)
        raw = self.body()
        try:
            if u.path == "/api/instructions":
                APP.need()
                name, path = APP.add_instructions(unquote(self.headers.get("X-Name") or "instructions.md"), raw,
                                                  overwrite=self.headers.get("X-Overwrite") == "1",
                                                  rename=self.headers.get("X-Rename") == "1",
                                                  use=self.headers.get("X-Use", "1") == "1")
                out = APP.new_page_info()
                out.update(saved=name, path=path, bytes=len(raw))
                return self.send(200, out)
            if u.path == "/api/upload":
                batch = self.headers.get("X-Batch") or "b"
                name = unquote(self.headers.get("X-Name") or "file")
                APP.batches.setdefault(batch, []).append((name, raw))
                return self.send(200, {"ok": True})
            d = json.loads(raw.decode("utf-8")) if raw else {}
            r = self.route(u.path, d)
            out = APP.state()
            if r is not None:
                out["reply"] = r
            return self.send(200, out)
        except Exists as e:
            return self.send(409, {"error": str(e), "exists": True})
        except Problem as e:
            return self.send(400, {"error": str(e)})
        except Exception as e:
            traceback.print_exc()
            return self.send(500, {"error": "Something went wrong: %s" % e})

    def route(self, path, d):
        a = APP
        free = ("/api/review/keep", "/api/review/cancel", "/api/review/redo", "/api/useindex", "/api/quit", "/api/refresh",
                "/api/uninstall/info", "/api/delete/info", "/api/delete/permission",
                "/api/reveal", "/api/claude/open", "/api/instr/read", "/api/instr/save", "/api/instr/use")
        if a.review and path not in free:
            raise Problem("Keep or cancel the change you are looking at first.")
        if path == "/api/open":
            a.open(d["repo"])
        elif path == "/api/refresh":
            refresh_path()
            a.hub.login = ""
            a.hub.site_names = None
        elif path == "/api/delete/info":
            return a.delete_info(d.get("repo") or "")
        elif path == "/api/delete/permission":
            a.delete_permission()
        elif path == "/api/delete":
            return a.delete_site(d.get("repo") or "", d.get("typed") or "", bool(d.get("backup", True)))
        elif path == "/api/login":
            if FAKE:
                a.hub.signed_out = False
            elif WIN:
                subprocess.Popen(["cmd", "/c", "gh auth login --web --git-protocol https & echo. & echo You can close this window. & pause"],
                                 creationflags=NEW_CONSOLE)
            else:
                raise Problem("Run 'gh auth login' in a terminal, then press Check again.")
        elif path == "/api/install":
            if not WIN:
                raise Problem("Install git and gh with your package manager, then press Check again.")
            cmds = []
            if not shutil.which("git"):
                cmds.append("winget install --id Git.Git -e --accept-source-agreements --accept-package-agreements")
            if not shutil.which("gh"):
                cmds.append("winget install --id GitHub.cli -e --accept-source-agreements --accept-package-agreements")
            if cmds:
                subprocess.Popen(["cmd", "/c", " & ".join(cmds) + " & echo. & echo Done. You can close this window. & pause"],
                                 creationflags=NEW_CONSOLE)
        elif path == "/api/import":
            files = a.batches.pop(d.get("batch") or "b", [])
            if not files:
                raise Problem("No files arrived. Try dropping them again.")
            return a.import_files(files, target=d.get("target") or None)
        elif path == "/api/review/keep":
            a.keep_review()
        elif path == "/api/review/cancel":
            a.cancel_review()
        elif path == "/api/review/redo":
            return a.redo_review(d.get("choices") or {})
        elif path == "/api/photos/strip":
            return a.strip_photos(d.get("files"))
        elif path == "/api/instr/read":
            a.need(files=False)
            return a.read_instructions(d.get("name", ""))
        elif path == "/api/instr/save":
            a.need(files=False)
            return a.save_instructions(d.get("name", ""), d.get("text", ""), d.get("original", ""),
                                       bool(d.get("overwrite")), bool(d.get("use")))
        elif path == "/api/instr/use":
            a.need(files=False)
            return a.use_instructions(d.get("name", ""))
        elif path == "/api/newpage/setup":
            return a.new_page_setup(d.get("md", ""), d.get("kind", "claude"))
        elif path == "/api/md/setup":
            return a.md_setup(d.get("kind") or "claude", d.get("base") or "", d.get("note") or "")
        elif path == "/api/md/take":
            return a.md_take(bool(d.get("use", True)))
        elif path == "/api/md/ignore":
            a.md_ignore()
        elif path == "/api/newpage/take":
            return a.inbox_take()
        elif path == "/api/newpage/ignore":
            a.inbox_ignore()
        elif path == "/api/fix":
            return a.quick_fix()
        elif path == "/api/fix/rebuild":
            a.rebuild_on_github()
        elif path == "/api/fix/fresh":
            a.fresh_copy()
        elif path == "/api/claude/copy":
            return a.to_claude(d["file"])
        elif path == "/api/claude/all":
            return a.all_to_claude(d.get("files"))
        elif path == "/api/claude/open":
            return a.open_claude(d.get("kind", "chat"), d.get("file", ""), d.get("q", ""))
        elif path == "/api/claude/take":
            return a.claude_take(d["file"])
        elif path == "/api/claude/ignore":
            a.claude_ignore(d["file"])
        elif path == "/api/reveal":
            return a.reveal(d["file"])
        elif path == "/api/browse":
            return a.browse()
        elif path == "/api/useindex":
            a.use_held_index(d["token"], bool(d.get("asPage")))
        elif path == "/api/newsite":
            a.new_site(d.get("title", ""))
        elif path == "/api/source":
            return a.save_source(d["file"], d.get("text", ""), d.get("rev", ""), d.get("fold", "all"))
        elif path == "/api/element":
            return a.save_element(d["file"], d["start"], d["end"], d.get("rev", ""), d.get("text", ""), d.get("fold", "all"))
        elif path == "/api/revert":
            a.revert_source(d["file"])
        elif path == "/api/publish":
            a.publish()
        elif path == "/api/lock/show":
            return a.lock_show()
        elif path == "/api/lock/suggest":
            return {"suggestion": lock.suggest()}
        elif path == "/api/lock/set":
            a.lock_set(d.get("password", ""), d.get("details"))
        elif path == "/api/lock/details":
            a.lock_details(d.get("details", ""))
        elif path == "/api/lock/remember":
            a.lock_remember(d.get("password", ""))
        elif path == "/api/lock/off":
            a.lock_off()
        elif path == "/api/images/count":
            return a.images_count(d.get("files"))
        elif path == "/api/images/set":
            a.images_set(bool(d.get("on", True)))
        elif path == "/api/discard":
            a.discard()
        elif path == "/api/undo":
            a.undo()
        elif path == "/api/signout/info":
            return a.sign_out_info()
        elif path == "/api/signout":
            a.sign_out(bool(d.get("forget")))
        elif path == "/api/uninstall/info":
            return a.uninstall_info()
        elif path == "/api/uninstall":
            done = a.uninstall(bool(d.get("keepInstructions", True)), bool(d.get("signOut")))
            threading.Thread(target=a.remove_app_and_exit, daemon=True).start()
            return done
        elif path == "/api/quit":
            threading.Thread(target=lambda: (time.sleep(0.3), os._exit(0)), daemon=True).start()
        else:
            a.need()
            with a.lock:
                s = a.site
                if path == "/api/card":
                    s.set_card(d["file"], d["fields"], keep=d.get("keep", True))
                    if d.get("keep") is False and d["file"] in s.kept:
                        s.kept.remove(d["file"])
                elif path == "/api/rebuild":
                    s.rebuild_card(d["file"], d.get("mode"))
                elif path == "/api/tab":
                    s.rename_tab(d["file"], d["label"])
                elif path == "/api/reorder":
                    if not s.reorder(d["files"]):
                        raise Problem("Could not reorder the tabs.")
                elif path == "/api/remove":
                    t = s._tab(d["file"])
                    if t is None:
                        raise Problem("That page is not on the site.")
                    if len(s.tabs) <= 1:
                        raise Problem("A site needs at least one page.")
                    label = t["label"]
                    s.remove_page(d["file"])
                    a.say("Removed '%s'." % label)
                elif path == "/api/remove-many":
                    files = [f for f in (d.get("files") or []) if s._tab(f) is not None]
                    if not files:
                        raise Problem("Choose at least one page.")
                    if len(s.tabs) - len(files) < 1:
                        raise Problem("A site needs at least one page. Leave one unchecked.")
                    for f in files:
                        s.remove_page(f)
                    a.say("Removed %d page%s." % (len(files), "" if len(files) == 1 else "s"))
                elif path == "/api/zoom":
                    z = int(d["zoom"])
                    if not 50 <= z <= 200:
                        raise Problem("Zoom has to be between 50 and 200.")
                    s.zoom = z
                elif path == "/api/title":
                    if d.get("title", "").strip():
                        s.title = d["title"].strip()
                elif path == "/api/makeindex":
                    if not s.create_index():
                        raise Problem("This site already has an index page.")
                elif path == "/api/tidy":
                    pass
                else:
                    raise Problem("Unknown request.")
                a.changed()
        return None


class Preview(BaseHTTPRequestHandler):
    """Serves the working copy so the site can be looked at before it is published."""
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    def do_GET(self):
        u = urlparse(self.path)
        root = os.path.normpath(APP.dir) if APP.dir else None
        rel = unquote(u.path).lstrip("/")
        if not root:
            return self._send(404, b"No site is open.", "text/plain")
        p = os.path.normpath(os.path.join(root, *rel.split("/"))) if rel else root
        if not (p == root or p.startswith(root + os.sep)) or os.sep + ".git" in p[len(root):]:
            return self._send(403, b"Not allowed.", "text/plain")
        if os.path.isdir(p):
            p = os.path.join(p, "index.html")
        tree = parse_qs(u.query).get("tree", [""])[0]
        if tree:
            if not APP.review or tree != APP.review["tree"]:
                return self._send(404, b"Not found.", "text/plain")
            relp = os.path.relpath(p, root).replace(os.sep, "/")
            try:
                r = subprocess.run(["git", "-C", root, "cat-file", "blob", "%s:%s" % (tree, relp)],
                                   capture_output=True, creationflags=NO_WINDOW, timeout=60)
            except Exception:
                r = None
            if r is None or r.returncode != 0:
                return self._send(200, NEWPAGE.encode("utf-8"), "text/html; charset=utf-8")
            data = r.stdout
        elif not os.path.isfile(p):
            # While a change is being looked at, the Before page can still point at a picture the change deleted
            # (Delete the photos): give it the picture as it was.
            data = None
            if APP.review and not p.lower().endswith((".html", ".htm")):
                relp = os.path.relpath(p, root).replace(os.sep, "/")
                try:
                    r = subprocess.run(["git", "-C", root, "cat-file", "blob", "%s:%s" % (APP.review["tree"], relp)],
                                       capture_output=True, creationflags=NO_WINDOW, timeout=60)
                    data = r.stdout if r.returncode == 0 else None
                except Exception:
                    data = None
            if data is None:
                return self._send(404, b"Not found.", "text/plain")
        else:
            with open(p, "rb") as f:
                data = f.read()
        ctype = mimetypes.guess_type(p)[0] or "application/octet-stream"
        if APP.images_off and p.lower().endswith(lock.IMAGE_FILES):
            return self._send(404, b"Images are off.", "text/plain")
        if p.lower().endswith((".html", ".htm")) and "inspect=1" in u.query and not tree:
            try:
                text, spans = APP._spans(p)
                text = annotate(text, spans)
                if APP.images_off:
                    text = lock.strip_images(text)[0]
                i = text.lower().rfind("</body>")
                text = text[:i] + INSPECT + text[i:] if i != -1 else text + INSPECT
                return self._send(200, text.encode("utf-8"), "text/html; charset=utf-8")
            except Exception:
                traceback.print_exc()          # fall through: show the page as it is
        if p.lower().endswith((".html", ".htm")):
            ctype = "text/html; charset=utf-8"
            if APP.images_off:
                data = lock.strip_images(lock._text(data))[0].encode("utf-8")
            if "keep=1" in u.query:
                i = data.lower().rfind(b"</body>")
                inj = KEEP.encode("utf-8")
                data = data[:i] + inj + data[i:] if i != -1 else data + inj
            elif "sp=1" in u.query:
                i = data.lower().rfind(b"</body>")
                inj = INJECT.encode("utf-8")
                data = data[:i] + inj + data[i:] if i != -1 else data + inj
        self._send(200, data, ctype)

    def _send(self, code, data, ctype):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionError):
            pass


def already_running():
    try:
        with urllib.request.urlopen("http://127.0.0.1:%d/api/ping" % PORT, timeout=1.5) as r:
            return json.loads(r.read().decode()).get("app") == "SitePublisher"
    except Exception:
        return False


def main():
    url = "http://127.0.0.1:%d/" % PORT
    quiet = "--no-browser" in sys.argv
    if already_running():
        print("Site Publisher is already running. Opening it in your browser.")
        if not quiet:
            webbrowser.open(url)
        return
    os.makedirs(DATA, exist_ok=True)
    try:
        main_srv = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
        prev_srv = ThreadingHTTPServer(("127.0.0.1", PORT + 1), Preview)
    except OSError as e:
        print("Could not start: another program is using port %d (%s)." % (PORT, e))
        input("Press Enter to close.")
        return
    main_srv.daemon_threads = prev_srv.daemon_threads = True
    threading.Thread(target=prev_srv.serve_forever, daemon=True).start()
    print("")
    print("  Site Publisher is running.")
    print("  It is open in your browser at %s" % url)
    print("")
    print("  Keep this window open while you use it. Close it (or press Quit in the app) when you are done.")
    if not quiet:
        threading.Timer(0.4, lambda: webbrowser.open(url)).start()
    try:
        main_srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
