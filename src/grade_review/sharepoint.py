"""SharePoint access with no app registration.

- List operations: SharePoint REST requests sent through the Power Automate bridge
  (see bridge.py), batched so each sync/worker pass needs only a few round trips.
- Files (roll-up PDFs, CSVs): written straight into the OneDrive-synced library folder.
"""

from __future__ import annotations

from pathlib import Path
from typing import Callable, Iterable
from urllib.parse import quote, unquote, urlsplit, urlunsplit

from .bridge import Bridge, Response
from .config import Config
from .schema import Column

JSON_HEADERS = {
    "Accept": "application/json;odata=nometadata",
    "Content-Type": "application/json;odata=nometadata",
}


class SharePointError(RuntimeError):
    pass


def _q(text: str) -> str:
    """Escape a string for a single-quoted OData literal."""
    return text.replace("'", "''")


_SAFE = "'=(),/*"


def _query(**params: str | None) -> str:
    parts = ["$" + k + "=" + quote(v, safe=_SAFE) for k, v in params.items() if v]
    return "?" + "&".join(parts) if parts else ""


class SharePoint:
    def __init__(self, cfg: Config, bridge: Bridge | None = None, progress: Callable[[str], None] = print):
        sp = cfg.sharepoint
        if not sp.library_local_path:
            raise SharePointError(
                "Set [sharepoint] library_local_path (the OneDrive-synced folder of the 'Grade Review Files' "
                "library) and library_url in config.toml. See docs/sharepoint-setup.md."
            )
        self.list_title = sp.list_name
        self.library_root = Path(sp.library_local_path)
        self.library_url = sp.library_url.rstrip("/")
        self.bridge = bridge or Bridge(self.library_root, timeout=sp.bridge_timeout_seconds, progress=progress)

    # ---- request builders (pure) -----------------------------------------
    @property
    def list_api(self) -> str:
        return f"_api/web/lists/getbytitle('{_q(self.list_title)}')"

    @staticmethod
    def req(method: str, uri: str, body: dict | None = None, merge: bool = False) -> dict:
        headers = dict(JSON_HEADERS)
        if merge:
            headers.update({"X-HTTP-Method": "MERGE", "IF-MATCH": "*"})
        return {"method": method, "uri": uri, "headers": headers, "body": body if body is not None else ""}

    def web_req(self) -> dict:
        return self.req("GET", "_api/web?$select=Title,Url")

    def fields_req(self) -> dict:
        return self.req("GET", f"{self.list_api}/fields{_query(select='InternalName', filter='Hidden eq false')}")

    def create_list_req(self) -> dict:
        return self.req("POST", "_api/web/lists", {"Title": self.list_title, "BaseTemplate": 100})

    def create_field_req(self, column: Column) -> dict:
        # Options 24 = keep our internal name (8) + add to the default view (16)
        return self.req("POST", f"{self.list_api}/fields/CreateFieldAsXml",
                        {"parameters": {"SchemaXml": column.schema_xml(), "Options": 24}})

    def items_req(self, select: Iterable[str], filter: str | None = None, expand: Iterable[str] = ()) -> dict:
        q = _query(top="5000", select=",".join(select), filter=filter, expand=",".join(expand) or None)
        return self.req("GET", f"{self.list_api}/items{q}")

    def create_item_req(self, fields: dict) -> dict:
        return self.req("POST", f"{self.list_api}/items", fields)

    def update_item_req(self, item_id: int | str, fields: dict) -> dict:
        return self.req("POST", f"{self.list_api}/items({int(item_id)})", fields, merge=True)

    def ensure_user_req(self, email: str) -> dict:
        return self.req("POST", "_api/web/ensureuser", {"logonName": f"i:0#.f|membership|{email}"})

    def file_req(self, server_relative_url: str) -> dict:
        return self.req("GET", f"_api/web/GetFileByServerRelativeUrl('{quote(_q(server_relative_url))}')/$value")

    # ---- execution ---------------------------------------------------------
    def run(self, requests: list[dict], check: bool = True) -> list[Response]:
        responses = self.bridge.call(requests)
        if check:
            failed = [(rq, rs) for rq, rs in zip(requests, responses) if not rs.ok]
            if failed:
                details = "; ".join(f"{rq['method']} {rq['uri'][:90]} -> {rs.status}: {rs.error_text()}" for rq, rs in failed[:3])
                raise SharePointError(f"{len(failed)} SharePoint request(s) failed: {details}")
        return responses

    # ---- high level ------------------------------------------------------
    def ping(self) -> dict:
        return self.run([self.web_req()])[0].body

    def setup(self, columns: list[Column]) -> tuple[bool, list[str]]:
        """Create the tracker list and any missing columns. Returns (list_created, columns_added)."""
        resp = self.run([self.fields_req()], check=False)[0]
        created = False
        if resp.status == 404:
            self.run([self.create_list_req()])
            have: set[str] = set()
            created = True
        elif resp.ok:
            have = {f["InternalName"] for f in resp.body.get("value", [])}
        else:
            raise SharePointError(f"Could not read list '{self.list_title}': {resp.status} {resp.error_text()}")
        missing = [c for c in columns if c.name not in have]
        requests = [self.create_field_req(c) for c in missing]
        # Columns that allow several people: (re)apply in case the list predates that setting.
        requests += [self.req("POST", f"{self.list_api}/fields/getbyinternalnameortitle('{c.name}')",
                              {"AllowMultipleValues": True}, merge=True)
                     for c in columns if c.kind == "people"]
        self.run(requests)
        return created, [c.name for c in missing]

    def items(self, select: Iterable[str], filter: str | None = None, expand: Iterable[str] = ()) -> list[dict]:
        resp = self.run([self.items_req(select, filter, expand)], check=False)[0]
        if resp.status == 404:
            raise SharePointError(f"List '{self.list_title}' not found; run `grade-review setup-list`.")
        if not resp.ok:
            raise SharePointError(f"Reading '{self.list_title}' failed: {resp.status} {resp.error_text()}")
        return resp.body.get("value", [])

    def ensure_users(self, emails: Iterable[str]) -> dict[str, int]:
        """email -> SharePoint user id (for Person columns). Unknown people are skipped."""
        emails = sorted({e.lower() for e in emails if e})
        if not emails:
            return {}
        responses = self.run([self.ensure_user_req(e) for e in emails], check=False)
        return {e: r.body["Id"] for e, r in zip(emails, responses) if r.ok and isinstance(r.body, dict) and "Id" in r.body}

    # ---- files (OneDrive-synced library) ------------------------------------
    def write_file(self, relative_path: str, data: bytes) -> str:
        """Save into the synced library; OneDrive uploads it. Returns its SharePoint URL."""
        path = self.library_root / relative_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return file_url(self.library_url, relative_path)


def file_url(library_url: str, relative_path: str) -> str:
    """Fully percent-encoded URL (no spaces), so it works as a markdown link in approvals."""
    parts = urlsplit(library_url.rstrip("/"))
    path = quote(unquote(parts.path)) + "/" + quote(relative_path.replace("\\", "/"))
    return urlunsplit((parts.scheme, parts.netloc, path, "", ""))
