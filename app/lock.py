# Site Publisher - password lock
# Makes a locked copy of a site: every page is encrypted with a key made from the password, and is
# replaced by a small "type the password" screen that unlocks it in the visitor's browser.
#
# How it is locked
#   key  = PBKDF2-SHA256(password, salt, 200 000 rounds) -> 64 bytes: 32 for AES-256, 32 for HMAC-SHA256
#   page = AES-256-CBC(page), then HMAC-SHA256 over iv + ciphertext (a wrong password is caught by the HMAC)
#   The browser does the same with its built-in Web Crypto. After the password is typed once, the key is
#   kept in that browser, so it is not asked again until the password changes (a new key no longer fits).
#   The salt stays the same for a site, so publishing again with the same password logs nobody out.
#
# AES is not in Python's standard library, so the encrypting itself is done by Windows' own PowerShell
# (.NET), which every Windows computer has. If the 'cryptography' package happens to be installed it is
# used instead. Standard library only otherwise.

import base64
import hashlib
import hmac
import html
import json
import os
import re
import secrets
import shutil
import subprocess
import tempfile

BRANCH = "protected-site"          # the branch GitHub Pages serves while a site has a password
CONFIG = ".site-lock.json"         # kept on that branch: which branch the real files are on, salt, check value
ITER = 200000
SKIP = {"README.md", "site.json", CONFIG}     # not copied to the locked copy (site.json lists every page title)
NO_WINDOW = 0x08000000 if os.name == "nt" else 0

ALPHABET = "abcdefghijkmnopqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789"   # no 0/O, 1/l/I look-alikes


class LockError(Exception):
    """Something went wrong while locking, with a message meant for the person using the app."""


# --- passwords and keys -----------------------------------------------------------
def suggest():
    """A random password: 16 letters and numbers in groups of four, e.g. k7Qm-xP4t-Rw9z-Hc3n (about 94 bits)."""
    while True:
        c = "".join(secrets.choice(ALPHABET) for _ in range(16))
        if any(x.islower() for x in c) and any(x.isupper() for x in c) and any(x.isdigit() for x in c):
            return "-".join(c[i:i + 4] for i in range(0, 16, 4))


def new_salt():
    return secrets.token_hex(16)


def derive(password, salt_hex):
    return hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), bytes.fromhex(salt_hex), ITER, 64)


def check_value(key):
    """Lets the app tell whether a typed password is the site's password, without storing the password."""
    return hmac.new(key[32:], b"site-publisher:check", hashlib.sha256).hexdigest()


def key_id(salt_hex):
    return hashlib.sha256(bytes.fromhex(salt_hex)).hexdigest()[:12]


# --- AES-256-CBC --------------------------------------------------------------------
PS_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
function ConvertFrom-Hex([string]$h) { $b = New-Object byte[] ($h.Length / 2); for ($i = 0; $i -lt $b.Length; $i++) { $b[$i] = [Convert]::ToByte($h.Substring($i * 2, 2), 16) }; return ,$b }
$job = Get-Content -Raw -LiteralPath $args[0] | ConvertFrom-Json
$aes = [System.Security.Cryptography.Aes]::Create()
$aes.Mode = [System.Security.Cryptography.CipherMode]::CBC
$aes.Padding = [System.Security.Cryptography.PaddingMode]::PKCS7
$aes.Key = ConvertFrom-Hex $job.key
foreach ($f in $job.files) {
    $aes.IV = ConvertFrom-Hex $f.iv
    if ($job.decrypt) { $enc = $aes.CreateDecryptor() } else { $enc = $aes.CreateEncryptor() }
    $b = [System.IO.File]::ReadAllBytes($f.src)
    $c = $enc.TransformFinalBlock($b, 0, $b.Length)
    [System.IO.File]::WriteAllBytes($f.dst, $c)
    $enc.Dispose()
}
'ok'
"""


def _powershell():
    for name in ("powershell", "pwsh"):
        p = shutil.which(name)
        if p:
            return p
    if os.name == "nt":
        p = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "WindowsPowerShell", "v1.0", "powershell.exe")
        if os.path.isfile(p):
            return p
    return None


def encrypt_many(key32, items, work):
    """items: [(iv, plaintext bytes)]. Returns the ciphertexts, in order."""
    return _aes_many(key32, items, work, False)


def decrypt_many(key32, items, work):
    """items: [(iv, ciphertext bytes)]. Returns the plaintexts, in order. Check the HMAC before calling this."""
    return _aes_many(key32, items, work, True)


def _aes_many(key32, items, work, decrypt):
    if not items:
        return []
    try:
        from cryptography.hazmat.primitives import padding
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    except Exception:
        Cipher = None
    if Cipher is not None and not os.environ.get("SP_LOCK_POWERSHELL"):
        out = []
        for iv, data in items:
            if decrypt:
                d = Cipher(algorithms.AES(key32), modes.CBC(iv)).decryptor()
                u = padding.PKCS7(128).unpadder()
                out.append(u.update(d.update(data) + d.finalize()) + u.finalize())
            else:
                p = padding.PKCS7(128).padder()
                data = p.update(data) + p.finalize()
                e = Cipher(algorithms.AES(key32), modes.CBC(iv)).encryptor()
                out.append(e.update(data) + e.finalize())
        return out
    ps = _powershell()
    if not ps:
        raise LockError("Locking pages needs Windows PowerShell, which was not found on this computer.")
    d = tempfile.mkdtemp(prefix="enc-", dir=work)
    try:
        files = []
        for i, (iv, pt) in enumerate(items):
            src, dst = os.path.join(d, "%d.in" % i), os.path.join(d, "%d.out" % i)
            with open(src, "wb") as f:
                f.write(pt)
            files.append({"src": src, "dst": dst, "iv": iv.hex()})
        job = os.path.join(d, "job.json")
        with open(job, "w", encoding="utf-8") as f:
            json.dump({"key": key32.hex(), "decrypt": bool(decrypt), "files": files}, f)
        script = os.path.join(d, "encrypt.ps1")
        with open(script, "w", encoding="utf-8-sig") as f:
            f.write(PS_SCRIPT)
        try:
            p = subprocess.run([ps, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", script, job],
                               capture_output=True, timeout=600, creationflags=NO_WINDOW)
        except subprocess.TimeoutExpired:
            raise LockError("Locking the pages took too long and was stopped.")
        if p.returncode != 0:
            msg = (p.stderr.decode("utf-8", "replace") or p.stdout.decode("utf-8", "replace")).strip()
            raise LockError("Could not %s the pages: %s" % ("unlock" if decrypt else "lock",
                                                             msg.splitlines()[0] if msg else "PowerShell failed"))
        out = []
        for f in files:
            with open(f["dst"], "rb") as g:
                out.append(g.read())
        return out
    finally:
        shutil.rmtree(d, ignore_errors=True)


# --- the locked copy ---------------------------------------------------------------
def _text(raw):
    if raw[:3] == b"\xef\xbb\xbf":
        return raw[3:].decode("utf-8", "replace")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("latin-1")


def clean_link(url):
    """The optional 'details' link shown on the password screen: https only."""
    url = (url or "").strip()
    if not url:
        return ""
    if not url.lower().startswith("https://") or any(c in url for c in ' "<>\n\r\t'):
        raise LockError("The link has to be a full web address that starts with https://")
    return url


# --- images off ----------------------------------------------------------------------
# The photos are taken out of the copy GitHub shows. The pages here and on the main branch keep them.
IMAGE_FILES = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".avif", ".bmp", ".tif", ".tiff", ".heic", ".heif")
_TAG = r'(?:[^>"\']|"[^"]*"|\'[^\']*\')*'           # the inside of a tag, with quoted values that may hold '>'
_ASIDE = re.compile(r'<aside\b(?=[^>]*\bclass\s*=\s*["\'][^"\']*\bphotos\b)' + _TAG + r'>.*?</aside\s*>', re.I | re.S)
_FIGURE = re.compile(r'<figure\b(?=[^>]*\bclass\s*=\s*["\'][^"\']*\bphoto\b)' + _TAG + r'>.*?</figure\s*>', re.I | re.S)
_PICTURE = re.compile(r'<picture\b.*?</picture\s*>', re.I | re.S)
_IMG = re.compile(r'<img\b' + _TAG + r'>', re.I)
_SRC = re.compile(r'\b(?:src|srcset)\s*=', re.I)
_SVG_IMAGE = re.compile(r'<image\b(?=[^>]*?\bhref\s*=\s*["\']\s*data:image)' + _TAG + r'(?:/>|>.*?</image\s*>)', re.I | re.S)
_CSS_URL = re.compile(r'url\(\s*["\']?\s*data:image/[^)]*\)', re.I)
_HEAD_END = re.compile(r'</head\s*>', re.I)
NO_PHOTO_CSS = ('<style id="sp-no-images">.block{grid-template-columns:minmax(0,1fr)!important}'
                '.photos{display:none!important}</style>')


def count_images(text):
    return sum(1 for m in _IMG.finditer(text) if _SRC.search(m.group(0))) + len(_SVG_IMAGE.findall(text))


def strip_images(text):
    """The page without its photos. Drawings (SVG), math and interactive figures stay. Returns (text, removed)."""
    removed = count_images(text)
    if not removed and not _CSS_URL.search(text) and not _PICTURE.search(text):
        return text, 0
    had_panel = bool(_ASIDE.search(text))
    text = _ASIDE.sub("", text)
    text = _FIGURE.sub("", text)
    text = _PICTURE.sub("", text)
    text = _IMG.sub(lambda m: "" if _SRC.search(m.group(0)) else m.group(0), text)   # <img alt=""> holders stay
    text = _SVG_IMAGE.sub("", text)
    text = _CSS_URL.sub("none", text)
    if had_panel:   # the text takes the space the photo column had
        m = _HEAD_END.search(text)
        text = text[:m.start()] + NO_PHOTO_CSS + text[m.start():] if m else NO_PHOTO_CSS + text
    return text, removed


def strip_folder(folder):
    """Take the photos out of every page in folder, and delete picture files. Returns the number removed."""
    total = 0
    for root, dirs, files in os.walk(folder):
        dirs[:] = [x for x in dirs if x not in (".git", ".github")]
        for name in files:
            p = os.path.join(root, name)
            low = name.lower()
            if low.endswith(IMAGE_FILES):
                os.remove(p)
            elif low.endswith((".html", ".htm")):
                with open(p, "rb") as f:
                    raw = f.read()
                text, n = strip_images(_text(raw))
                if n or text != _text(raw):
                    with open(p, "w", encoding="utf-8", newline="") as f:
                        f.write(text)
                total += n
    return total


def plain_folder(folder, source_branch, source_commit="", images=False):
    """Settings for a copy that is shown without a password (only the images are off)."""
    with open(os.path.join(folder, ".nojekyll"), "w") as f:
        f.write("")
    with open(os.path.join(folder, CONFIG), "w", encoding="utf-8", newline="\n") as f:
        json.dump({"v": 1, "sourceBranch": source_branch, "sourceCommit": source_commit, "images": bool(images)}, f, indent=2)
        f.write("\n")


def lock_folder(folder, password, salt_hex, title, source_branch, source_commit="", details="", images=True):
    """Encrypt every .html page in folder in place, and write the lock settings. Returns the number of pages."""
    key = derive(password, salt_hex)
    enc_key, mac_key = key[:32], key[32:]
    pages = []
    for root, dirs, files in os.walk(folder):
        dirs[:] = [x for x in dirs if x not in (".git", ".github")]
        for name in files:
            if name.lower().endswith((".html", ".htm")):
                pages.append(os.path.join(root, name))
    pages.sort()
    items = []
    for p in pages:
        with open(p, "rb") as f:
            pt = _text(f.read()).encode("utf-8")
        rel = os.path.relpath(p, folder).replace(os.sep, "/")
        # The same page with the same password always gives the same locked file, so only pages that
        # really changed are uploaded again.
        iv = hmac.new(mac_key, b"iv\0" + rel.encode("utf-8") + b"\0" + hashlib.sha256(pt).digest(), hashlib.sha256).digest()[:16]
        items.append((iv, pt))
    cts = encrypt_many(enc_key, items, os.path.dirname(folder))
    kid = key_id(salt_hex)
    for p, (iv, _), ct in zip(pages, items, cts):
        mac = hmac.new(mac_key, iv + ct, hashlib.sha256).hexdigest()
        cfg = {"v": 1, "id": kid, "salt": salt_hex, "iter": ITER, "iv": iv.hex(), "mac": mac}
        with open(p, "w", encoding="utf-8", newline="\n") as f:
            f.write(gate(title, cfg, base64.b64encode(ct).decode("ascii"), details))
    with open(os.path.join(folder, ".nojekyll"), "w") as f:
        f.write("")
    with open(os.path.join(folder, CONFIG), "w", encoding="utf-8", newline="\n") as f:
        json.dump({"v": 1, "sourceBranch": source_branch, "sourceCommit": source_commit, "salt": salt_hex,
                   "iter": ITER, "check": check_value(key), "details": details, "images": bool(images)}, f, indent=2)
        f.write("\n")
    return len(pages)


# --- the locked copy of the real files ---------------------------------------------------
# While a site has a password, GitHub must not hold a readable copy of the pages anywhere: the main
# branch would otherwise let anyone download them with "Download ZIP". So the real files go to GitHub
# as encrypted Git objects (commits, folders and files, each one sealed on its own) in a ".source" folder:
#
#   .source/info.json        salt and check value: which password opens this (nothing secret)
#   .source/head.json        sealed: which commit is the newest published version
#   .source/o/ab/cdef...     one sealed Git object each, named by a keyed hash of its id
#
# A sealed object is iv (16 bytes) + HMAC-SHA256 (32) + AES-256-CBC of the raw Git object ("blob 123\0...").
# The same object with the same password always gives the same file, so each publish only uploads what
# changed. The app turns the objects back into the exact same commits on any computer that knows the password.
SEAL_DIR = ".source"
SEAL_INFO = SEAL_DIR + "/info.json"
SEAL_HEAD = SEAL_DIR + "/head.json"
SEAL_OBJ = SEAL_DIR + "/o/"


def seal_info(key, salt_hex):
    return json.dumps({"v": 1, "about": "Encrypted copy of the site's files, made by Site Publisher.",
                       "salt": salt_hex, "iter": ITER, "check": check_value(key)}, indent=2) + "\n"


def object_path(key, sha_hex):
    n = hmac.new(key[32:], b"sp-name\0" + bytes.fromhex(sha_hex), hashlib.sha256).hexdigest()[:40]
    return SEAL_OBJ + n[:2] + "/" + n[2:]


def object_iv(key, sha_hex):
    return hmac.new(key[32:], b"sp-iv\0" + bytes.fromhex(sha_hex), hashlib.sha256).digest()[:16]


def _seal_mac(key, iv, ct):
    return hmac.new(key[32:], b"sp-obj\0" + iv + ct, hashlib.sha256).digest()


def seal_objects(key, objects, work):
    """objects: [(sha, raw Git object bytes)]. Returns {path in .source: file bytes}."""
    items = [(object_iv(key, sha), raw) for sha, raw in objects]
    cts = encrypt_many(key[:32], items, work)
    return {object_path(key, sha): iv + _seal_mac(key, iv, ct) + ct for (sha, _), (iv, _), ct in zip(objects, items, cts)}


def open_objects(key, files, work):
    """files: [sealed file bytes]. Returns [(sha, type, raw Git object bytes)]. Raises LockError if any was tampered with."""
    items = []
    for data in files:
        iv, mac, ct = data[:16], data[16:48], data[48:]
        if len(data) < 64 or not hmac.compare_digest(mac, _seal_mac(key, iv, ct)):
            raise LockError("A locked file on GitHub is damaged or was made with another password.")
        items.append((iv, ct))
    out = []
    for raw in decrypt_many(key[:32], items, work):
        head, _, body = raw.partition(b"\0")
        kind, _, size = head.partition(b" ")
        if kind not in (b"blob", b"tree", b"commit", b"tag") or not size.isdigit() or int(size) != len(body):
            raise LockError("A locked file on GitHub could not be read back.")
        out.append((hashlib.sha1(raw).hexdigest(), kind.decode(), raw))
    return out


def seal_head(key, head_sha, work):
    iv = secrets.token_bytes(16)
    pt = json.dumps({"head": head_sha}).encode("utf-8")
    ct = encrypt_many(key[:32], [(iv, pt)], work)[0]
    return json.dumps({"iv": iv.hex(), "mac": _seal_mac(key, iv, ct).hex(),
                       "data": base64.b64encode(ct).decode("ascii")}) + "\n"


def open_head(key, text, work):
    try:
        d = json.loads(text)
        iv, mac, ct = bytes.fromhex(d["iv"]), bytes.fromhex(d["mac"]), base64.b64decode(d["data"])
    except Exception:
        raise LockError("The locked copy on GitHub is damaged (head.json).")
    if not hmac.compare_digest(mac, _seal_mac(key, iv, ct)):
        raise LockError("The locked copy on GitHub was made with another password.")
    head = json.loads(decrypt_many(key[:32], [(iv, ct)], work)[0].decode("utf-8")).get("head", "")
    if not re.fullmatch(r"[0-9a-f]{40}", head or ""):
        raise LockError("The locked copy on GitHub is damaged (head.json).")
    return head


def seal_readme(title, url):
    return ("# %s\n\n"
            "This website has a password, so nothing in this repository can be read without it.\n\n"
            "- The **protected-site** branch is what the website shows. Every page in it asks for the password, "
            "including after downloading it.\n"
            "- The **.source** folder on this branch holds the original files, encrypted. Only Site Publisher, "
            "with the password, can turn them back into pages.\n\n"
            "%s" % (title or "Private site", ("Live site: %s\n" % url) if url else ""))


def password_fits(password, cfg):
    try:
        return hmac.compare_digest(check_value(derive(password, cfg["salt"])), cfg["check"])
    except Exception:
        return False


# --- the screen a visitor sees ----------------------------------------------------------
def gate(title, cfg, data_b64, details=""):
    docs = ('<a href="%s" target="_blank" rel="noopener">Google Docs</a>' % html.escape(details, quote=True)) if details else "Google Docs"
    return (GATE.replace("{{DETAILS}}", '<p class="details">Refer to %s for details.</p>' % docs)
            .replace("{{TITLE}}", html.escape(title or "Private site"))
            .replace("{{CFG}}", json.dumps(cfg, separators=(",", ":")))
            .replace("{{DATA}}", data_b64))


GATE = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex, nofollow">
<meta name="color-scheme" content="light dark">
<title>{{TITLE}}</title>
<style>
:root{--bg:#f6f7f9;--card:#fff;--text:#1d2127;--muted:#5f6b7a;--line:#e3e6eb;--accent:#2f6fed;--accent-bg:#e8f0fe;--bad:#c62f4f;--bad-bg:#fdecf0}
@media (prefers-color-scheme:dark){:root{--bg:#111418;--card:#181c21;--text:#e8ebef;--muted:#9aa4b1;--line:#2a3038;--accent:#7aa7ff;--accent-bg:#1e2a40;--bad:#ff7d9d;--bad-bg:#2e1921}}
*{box-sizing:border-box}
html,body{margin:0;min-height:100%;background:var(--bg)}
body{display:grid;place-items:center;min-height:100vh;min-height:100dvh;padding:24px 16px;color:var(--text);font:15px/1.5 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif}
main{width:100%;max-width:380px;background:var(--card);border:1px solid var(--line);border-radius:16px;padding:28px 26px 24px;box-shadow:0 1px 2px rgba(20,25,35,.05),0 10px 30px rgba(20,25,35,.07)}
main[hidden]{display:none}
.lock{width:44px;height:44px;border-radius:12px;background:var(--accent-bg);color:var(--accent);display:grid;place-items:center;margin-bottom:14px}
h1{font-size:20px;font-weight:650;margin:0 0 4px;overflow-wrap:anywhere}
p{margin:0;color:var(--muted)}
form{margin-top:18px;display:grid;gap:10px}
input{width:100%;font:inherit;font-size:16px;color:var(--text);background:var(--bg);border:1px solid var(--line);border-radius:10px;padding:10px 12px}
input:focus{outline:2px solid var(--accent);outline-offset:1px;border-color:transparent}
input[aria-invalid="true"]{border-color:var(--bad)}
button{font:inherit;font-weight:650;border:0;border-radius:10px;padding:10px 14px;background:var(--accent);color:#fff;cursor:pointer}
@media (prefers-color-scheme:dark){button{color:#0c1220}}
button:disabled{opacity:.6;cursor:default}
.err{color:var(--bad);background:var(--bad-bg);border-radius:9px;padding:7px 11px;font-size:14px}
.err[hidden]{display:none}
.details{margin-top:14px;padding-top:12px;border-top:1px solid var(--line);color:var(--text);font-size:14px}
.details a{color:var(--accent);font-weight:600;text-decoration:none}
.details a:hover{text-decoration:underline}
.note{font-size:13px;margin-top:8px}
</style>
</head>
<body>
<main id="gate" hidden>
<div class="lock" aria-hidden="true"><svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="4.5" y="10.5" width="15" height="10" rx="2.5"/><path d="M8 10.5V7.5a4 4 0 018 0v3"/></svg></div>
<h1>{{TITLE}}</h1>
<p>This site has a password.</p>
<form id="form" autocomplete="on">
<input type="password" id="pw" name="password" placeholder="Password" autocomplete="current-password" aria-label="Password" required>
<div class="err" id="err" role="alert" hidden>That is not the password. Try again.</div>
<button type="submit" id="go">Unlock</button>
</form>
{{DETAILS}}
<p class="note">You only need to type it once on this device.</p>
</main>
<noscript><main><h1>{{TITLE}}</h1><p>Turn on JavaScript to open this site.</p></main></noscript>
<script type="application/octet-stream" id="sp-data">{{DATA}}</script>
<script>
(function () {
  "use strict";
  var C = {{CFG}};
  var KEY = "sp-lock:" + C.id;
  var S = window.crypto && window.crypto.subtle;
  var done = false;
  // The page may only replace this screen once this screen has finished loading; before that the
  // browser would insert it into this screen instead.
  var ready = new Promise(function (r) { if (document.readyState === "complete") r(); else window.addEventListener("load", function () { r(); }); });
  function $(id) { return document.getElementById(id); }
  function hex(h) { var b = new Uint8Array(h.length / 2); for (var i = 0; i < b.length; i++) b[i] = parseInt(h.substr(i * 2, 2), 16); return b; }
  function toHex(b) { var s = ""; for (var i = 0; i < b.length; i++) s += (b[i] < 16 ? "0" : "") + b[i].toString(16); return s; }
  function b64(s) { var t = atob(s.replace(/\s+/g, "")), b = new Uint8Array(t.length); for (var i = 0; i < t.length; i++) b[i] = t.charCodeAt(i); return b; }
  function load() { try { return localStorage.getItem(KEY); } catch (e) { return null; } }
  function save(v) { try { if (v) localStorage.setItem(KEY, v); else localStorage.removeItem(KEY); } catch (e) {} }
  function derive(pw) {
    return S.importKey("raw", new TextEncoder().encode(pw), "PBKDF2", false, ["deriveBits"]).then(function (base) {
      return S.deriveBits({name: "PBKDF2", salt: hex(C.salt), iterations: C.iter, hash: "SHA-256"}, base, 512);
    }).then(function (bits) { return new Uint8Array(bits); });
  }
  // Resolves true and shows the page if the key fits, false if it does not.
  function unlock(raw, remember) {
    var iv = hex(C.iv), ct = b64($("sp-data").textContent), msg = new Uint8Array(iv.length + ct.length);
    msg.set(iv); msg.set(ct, iv.length);
    return S.importKey("raw", raw.slice(32, 64), {name: "HMAC", hash: "SHA-256"}, false, ["verify"]).then(function (mk) {
      return S.verify("HMAC", mk, hex(C.mac), msg);
    }).then(function (ok) {
      if (!ok || done) return false;
      return S.importKey("raw", raw.slice(0, 32), {name: "AES-CBC"}, false, ["decrypt"]).then(function (ek) {
        return S.decrypt({name: "AES-CBC", iv: iv}, ek, ct);
      }).then(function (pt) { return ready.then(function () { return pt; }); }).then(function (pt) {
        if (done) return true;
        done = true;
        if (remember) save(toHex(raw));
        var page = new TextDecoder().decode(pt);
        document.open(); document.write(page); document.close();
        // Inside the site's tab bar: let it see the new page, so links to other tabs keep working.
        try { if (window.frameElement) window.frameElement.dispatchEvent(new Event("load")); } catch (e) {}
        return true;
      });
    });
  }
  function ask() {
    var gate = $("gate"), pw = $("pw"), err = $("err"), go = $("go");
    gate.hidden = false; pw.focus();
    $("form").addEventListener("submit", function (e) {
      e.preventDefault();
      if (!pw.value) return;
      go.disabled = true; go.textContent = "Unlocking…"; err.hidden = true; pw.removeAttribute("aria-invalid");
      derive(pw.value).then(function (raw) { return unlock(raw, true); }).then(function (ok) {
        if (ok) return;
        go.disabled = false; go.textContent = "Unlock"; err.hidden = false; pw.setAttribute("aria-invalid", "true"); pw.select();
      }).catch(function () { go.disabled = false; go.textContent = "Unlock"; err.hidden = false; err.textContent = "This browser could not unlock the page."; });
    });
  }
  if (!S) {
    $("gate").hidden = false;
    $("form").hidden = true;
    $("err").hidden = false;
    $("err").textContent = location.protocol === "https:" ? "This browser is too old to open this site." : "Open this site through its https:// address.";
    return;
  }
  // Unlocked in another tab or page of this site: open here too.
  window.addEventListener("storage", function (e) { if (e.key === KEY && e.newValue && !done) unlock(hex(e.newValue), false); });
  var saved = load();
  if (saved && /^[0-9a-f]{128}$/.test(saved)) {
    unlock(hex(saved), false).then(function (ok) { if (!ok) { save(null); ask(); } }, function () { save(null); ask(); });
  } else {
    ask();
  }
})();
</script>
</body>
</html>
"""
