"use strict";
const element = id => document.getElementById(id);
const count = value => value.toLocaleString("zh-CN");
const size = 20;
let accounts = [], selected, offset = 0, read;
const searchKey = value => value.toLowerCase().replace(/\s/g, "");

function node(tag, text) {
  const content = document.createElement(tag);
  content.textContent = text;
  return content;
}

function directory() {
  const list = element("list");
  const search = searchKey(element("filter").value);
  list.replaceChildren();
  for (const account of accounts) {
    const aliases = [account.mp_id, account.source_id, account.name, ...account.aliases];
    if (!aliases.some(value => searchKey(value).includes(search))) continue;
    const button = node("button", "");
    button.className = "account";
    button.setAttribute("aria-current", String(account === selected));
    button.append(node("span", account.name), node("span", account.available ? count(account.available) : "待补录"));
    button.onclick = () => {
      if (selected !== account) {
        location.hash = account.mp_id;
      }
    };
    list.append(button);
  }
  if (!list.children.length) list.append(node("p", "未找到匹配的公众号"));
}

async function show(newOffset) {
  offset = newOffset;
  const account = selected;
  const list = element("articles");
  if (read) read.abort();
  const current = read = new AbortController();
  list.replaceChildren();
  element("previous").disabled = offset === 0;
  element("next").disabled = offset + size >= account.available;
  element("position").textContent = account.available
    ? count(offset+1) + " – " + count(Math.min(offset+size, account.available)) + " / " + count(account.available)
    : "暂无文章";
  try {
    const response = await fetch("/posts/" + account.mp_id + "?offset=" + offset + "&limit=" + size, {signal:current.signal});
    if (!response.ok) throw new Error();
    const rows = await response.json();
    if (current.signal.aborted) return;
    if (!rows.length) {
      const empty = node("p", "已确认公众号，尚未取得可公开的文章记录。");
      empty.id = "empty";
      list.append(empty);
    }
    for (const row of rows) {
      const card = document.createElement("article");
      const link = node("a", row.title);
      link.href = row.url;
      link.target = "_blank";
      link.rel = "noopener noreferrer";
      card.append(link);
      if (row.summary) card.append(node("p", row.summary));
      const format = row.gallery_size ? "图集 · "+row.gallery_size+" 张" : row.full ? "已收录正文" : "原文见微信";
      const date = row.published.slice(0,10) || "发布时间待核实";
      const note = node("small", date + (row.snapshot_date ? "（日期取自历史订阅）" : "") + "　·　" + format);
      if (row.campus_url) {
        const reference = node("a", "校内出处 ↗");
        reference.href = row.campus_url;
        reference.target = "_blank";
        reference.rel = "noopener noreferrer";
        note.append("　·　", reference);
      }
      card.append(note);
      list.append(card);
    }
  } catch {
    if (!current.signal.aborted) element("status").textContent = "文章读取失败，请刷新重试。";
  }
}

function select() {
  selected = accounts.find(a=>a.mp_id===location.hash.slice(1)) ?? accounts[0];
  directory();
  if (!selected) return;
  element("identity").textContent = [selected.mp_id,...selected.aliases].join(" · ");
  element("name").textContent = selected.name;
  element("subscribe").href = "/feed/" + selected.mp_id + ".rss";
  const dates = selected.earliest
    ? selected.earliest.slice(0,10)+" 至 "+selected.latest.slice(0,10)
    : "发布时间待核实";
  const coverage = selected.available
    ? [dates, count(selected.available)+" 篇", count(selected.bodies)+" 篇正文",count(selected.galleries)+" 篇图集",count(selected.covers)+" 张封面"]
    : ["历史记录待补充"];
  element("coverage").replaceChildren(...coverage.map(text=>node("span",text)));
  element("file").value = "";
  element("upload").disabled = true;
  element("import").open = false;
  element("status").textContent = "";
  show(0);
}

async function load() {
  const response = await fetch("/accounts");
  if (!response.ok) throw new Error();
  accounts = (await response.json()).sort((a,b) => b.latest.localeCompare(a.latest) || a.name.localeCompare(b.name,"zh-CN"));
  const total = accounts.reduce((n,a)=>n+a.available,0);
  const covered = accounts.filter(a=>a.available).length;
  element("numbers").replaceChildren(...[accounts.length + " 个公众号", covered + " 个有记录", "已收录 " + count(total) + " 篇"].map(text=>node("span",text)));
  select();
}

element("filter").oninput = directory;
element("previous").onclick = () => { show(offset-size); element("name").scrollIntoView(); };
element("next").onclick = () => { show(offset+size); element("name").scrollIntoView(); };
element("file").onchange = () => { element("upload").disabled = !element("file").files.length; };
element("upload").onclick = async () => {
  const file = element("file").files[0];
  if (!file || !selected) return;
  const account = selected;
  element("upload").disabled = true;
  try {
    const kind = file.name.split(".").pop().toLowerCase();
    if (!/^(csv|rss|xml|html|htm)$/.test(kind) || file.size>12*1024*1024) throw new Error();
    const response = await fetch("/import/"+account.mp_id+"/"+kind,
      {method:"POST",headers:{"Content-Type":"application/octet-stream"},body:file});
    if (!response.ok) throw new Error();
    const result = await response.json();
    await load();
    element("status").textContent = account.name+" 已读取 "+result.scanned+" 篇，新增 "+(result.inserted||0)+" 篇，更新 "+(result.updated||0)+" 篇。";
  } catch {
    element("status").textContent = "未能导入，请检查格式、公众号、原文链接及发布日期。";
    element("upload").disabled = false;
  }
};
window.onhashchange = select;
load().catch(() => {element("numbers").textContent="未能读取本地归档。";});
