/* 顶栏版本行：产品名下方显示 版本号 · 最后更新日期 · 看最新版。
   刻意用裸 fetch 并静默失败——后端没有 /api/version（旧版本）时这一行不显示，
   不弹错、不打断任何流程。 */

const el = (id) => document.getElementById(id);

function render(info) {
  const box = el("appbarVersion");
  if (!box || !info || !info.display) return;

  box.textContent = "";

  const ver = document.createElement("span");
  ver.textContent = info.display;
  ver.title = info.commit ? `提交 ${info.commit}` : "未取到 commit（源码包不含 .git）";
  box.appendChild(ver);

  if (info.build_date) {
    const date = document.createElement("span");
    date.className = "appbar-version-date";
    date.textContent = ` · 更新于 ${info.build_date}`;
    box.appendChild(date);
  }

  if (info.latest_url) {
    const link = document.createElement("a");
    link.className = "appbar-version-link";
    link.href = info.latest_url;
    link.target = "_blank";
    link.rel = "noopener noreferrer";
    link.textContent = "看最新版";
    link.title = "打开项目主页，对照你当前的版本是不是最新的";
    box.appendChild(document.createTextNode(" · "));
    box.appendChild(link);
  }

  box.hidden = false;
}

async function loadVersion() {
  try {
    const response = await fetch("/api/version");
    if (!response.ok) return;
    render(await response.json());
  } catch {
    /* 拿不到版本就不显示，不影响使用 */
  }
}

loadVersion();
