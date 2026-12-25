"""Git 仓库内容源（GitHub / GitLab / 自建）。

代码仓库里的「知识」其实都躺在 Markdown 里 —— README、设计文档、部署手册、
`docs/` 目录。这里按分支取全量文件树，只挑文档类扩展名，按原路径入库，
所以「文档在仓库哪个目录」这件事在知识库里也还能看出来。

Git 的文件没有「修改时间」（tree API 不返回），所以增量用 **blob sha** 判断：
只要文件内容没变，sha 就不变，一个字节都不用下。
"""

from __future__ import annotations

from urllib.parse import quote

from src.integrations import http as ht
from src.integrations.sources.base import Item, Source, SourceError

_PAGE = 100
_MAX_FILES = 3000

# 仓库里这些目录不含知识，只有噪声（还有体积）
_SKIP_PARTS = {
    "node_modules", ".git", "dist", "build", "out", "target", "vendor",
    ".venv", "venv", "__pycache__", ".idea", ".vscode", "coverage", ".next",
    "site-packages", "third_party", "assets", "static", "public",
}

# 只拉文档，不拉代码本身（代码进知识库既没用又占额度）
_DOC_EXTENSIONS = (
    ".md", ".markdown", ".mdx", ".txt", ".rst", ".adoc", ".org",
    ".pdf", ".docx", ".docm", ".doc", ".pptx", ".pptm", ".ppt",
    ".xlsx", ".xlsm", ".csv",
)


class GitRepoSource(Source):
    name = "git_repo"
    label = "Git 仓库文档"
    required = ("repo",)
    doc_prefix = "Git"
    extensions = _DOC_EXTENSIONS

    # ---------------------------- 基础 ----------------------------

    @property
    def provider(self) -> str:
        return (self.value("provider") or "github").lower()

    @property
    def ref(self) -> str:
        return self.value("ref") or "main"

    def _headers(self) -> dict:
        token = self.value("token")
        if self.provider == "gitlab":
            headers = {"Accept": "application/json"}
            if token:
                headers["PRIVATE-TOKEN"] = token
            return headers
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        if token:
            headers["Authorization"] = f"Bearer {token}"
        return headers

    def _host(self) -> str:
        default = "https://gitlab.com" if self.provider == "gitlab" else "https://api.github.com"
        return (self.value("host") or default).rstrip("/")

    def _project(self) -> str:
        repo = self.value("repo").strip().strip("/")
        if not repo:
            raise SourceError("Git 源缺少 repo（形如 owner/name 或 group/sub/project）")
        return quote(repo, safe="") if self.provider == "gitlab" else repo

    def _wanted(self, path: str) -> bool:
        parts = [part.lower() for part in path.split("/")]
        if any(part in _SKIP_PARTS for part in parts[:-1]):
            return False
        prefix = self.value("path").strip("/")
        if prefix and not path.startswith(prefix + "/") and path != prefix:
            return False
        return self.accept(path)

    # ---------------------------- 列举 ----------------------------

    def _github_sha(self, repo: str) -> str:
        """分支名带斜杠（如 feature/docs）会让 tree 接口的路径解析歧义，
        先换成 commit sha 再取树 —— 顺便也把「同一分支不同时刻」钉死。"""
        ref = self.ref
        if len(ref) == 40 and all(char in "0123456789abcdef" for char in ref.lower()):
            return ref
        cache: dict[str, str] = self.__dict__.setdefault("_sha_cache", {})
        key = f"{repo}@{ref}"
        if key in cache:
            return cache[key]
        data = ht.request(
            "GET",
            f"{self._host()}/repos/{repo}/commits/{quote(ref, safe='')}",
            headers=self._headers(),
        )
        sha = str(data.get("sha") or "")
        if not sha:
            raise SourceError(f"GitHub 上找不到分支 / 提交：{ref}")
        cache[key] = sha
        return sha

    def collect(self) -> list[Item]:
        return self._collect_gitlab() if self.provider == "gitlab" else self._collect_github()

    def _collect_github(self) -> list[Item]:
        repo = self._project()
        tree_ref = self._github_sha(repo)
        data = ht.request(
            "GET",
            f"{self._host()}/repos/{repo}/git/trees/{tree_ref}",
            params={"recursive": "1"},
            headers=self._headers(),
        )
        if data.get("message") and not data.get("tree"):
            raise SourceError(f"GitHub 返回错误：{data.get('message')}（核对 repo / ref / token 权限）")

        out: list[Item] = []
        for row in data.get("tree") or []:
            if str(row.get("type") or "") != "blob":
                continue
            path = str(row.get("path") or "")
            if not path or not self._wanted(path):
                continue
            out.append(
                Item(
                    id=path,
                    title=path.rsplit("/", 1)[-1],
                    filename=f"{self.doc_prefix}/{path}",
                    updated="",
                    size=int(row.get("size") or 0),
                    kind="blob",
                    url=f"https://github.com/{repo}/blob/{self.ref}/{path}",
                    extra={"rev": str(row.get("sha") or "")},
                )
            )
            if len(out) >= _MAX_FILES:
                break
        if data.get("truncated"):
            # 仓库太大，GitHub 只给了部分树 —— 提示用户配 path 缩小范围
            pass
        return out

    def _collect_gitlab(self) -> list[Item]:
        project = self._project()
        out: list[Item] = []
        page = 1

        while page <= 100 and len(out) < _MAX_FILES:
            rows = ht.request(
                "GET",
                f"{self._host()}/api/v4/projects/{project}/repository/tree",
                params={"recursive": "true", "per_page": _PAGE, "page": page, "ref": self.ref},
                headers=self._headers(),
            )
            if isinstance(rows, dict):
                raise SourceError(f"GitLab 返回错误：{rows.get('message') or rows}")
            if not rows:
                break
            for row in rows:
                if str(row.get("type") or "") != "blob":
                    continue
                path = str(row.get("path") or "")
                if not path or not self._wanted(path):
                    continue
                out.append(
                    Item(
                        id=path,
                        title=path.rsplit("/", 1)[-1],
                        filename=f"{self.doc_prefix}/{path}",
                        updated="",
                        size=0,
                        kind="blob",
                        url=f"{self._host()}/{self.value('repo')}/-/blob/{self.ref}/{path}",
                        extra={"rev": str(row.get("id") or "")},
                    )
                )
                if len(out) >= _MAX_FILES:
                    break
            if len(rows) < _PAGE:
                break
            page += 1
        return out

    # ---------------------------- 取内容 ----------------------------

    def fetch(self, item: Item) -> bytes:
        if self.provider == "gitlab":
            project = self._project()
            url = (
                f"{self._host()}/api/v4/projects/{project}"
                f"/repository/files/{quote(item.id, safe='')}/raw"
                f"?ref={quote(self.ref, safe='')}"
            )
            return ht.request_bytes(url, headers=self._headers())

        repo = self._project()
        headers = self._headers()
        # 要原始字节而不是 JSON：换个 Accept 就让接口直接吐文件内容，
        # 省掉 base64 解码，也不会被 contents API 的 1MB 限制卡住
        headers["Accept"] = "application/vnd.github.raw"
        return ht.request_bytes(
            f"{self._host()}/repos/{repo}/contents/{quote(item.id)}"
            f"?ref={quote(self.ref, safe='')}",
            headers=headers,
        )