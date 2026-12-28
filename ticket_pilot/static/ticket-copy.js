// Match the Autotask format in rendered text, including dynamically loaded
// ticket pickers, notes, service calls, diagnostics, and title fallbacks.
(() => {
  const number = /(\bT\d{8}\.\d{4}\b)/gi;
  const notice = document.createElement("div");
  notice.className = "copy-notice";
  notice.setAttribute("role", "status");
  document.body.append(notice);
  let timer;
  function decorate(node) {
    const parent = node.parentElement;
    if (!parent || parent.closest("script,style,textarea,select,[contenteditable],.ticket-copy,.copy-notice")) return;
    const parts = node.data.split(number);
    if (parts.length === 1) return;
    node.replaceWith(...parts.map((part, index) => {
      if (index % 2 === 0) return part;
      const link = document.createElement("span");
      link.className = "ticket-copy";
      link.tabIndex = 0;
      link.setAttribute("role", "button");
      link.setAttribute("aria-label", "Copy " + part);
      link.title = "Copy ticket number";
      link.textContent = part;
      return link;
    }));
  }

  function scan(root) {
    if (root.nodeType === Node.TEXT_NODE) return decorate(root);
    const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
    const matches = [];
    while (walker.nextNode()) {
      if (walker.currentNode.data.search(number) >= 0) matches.push(walker.currentNode);
    }
    matches.forEach(decorate);
  }
  scan(document.body);
  new MutationObserver(records => {
    for (const record of records) {
      if (record.type === "characterData") decorate(record.target);
      else record.addedNodes.forEach(scan);
    }
  }).observe(document.body, { childList: true, subtree: true, characterData: true });

  async function copy(event) {
    if (event.type === "keydown" && !["Enter", " "].includes(event.key)) return;
    const link = event.target.closest(".ticket-copy");
    if (!link) return;
    // Do not open the review row or select the ticket behind the number.
    event.preventDefault();
    event.stopPropagation();
    try {
      if (navigator.clipboard?.writeText) {
        await navigator.clipboard.writeText(link.textContent);
      } else {
        const selection = window.getSelection();
        selection.selectAllChildren(link);
        if (!document.execCommand("copy")) throw new Error("Copy unavailable");
        selection.removeAllRanges();
      }
      notice.textContent = "Ticket number copied";
    } catch {
      const range = document.createRange();
      range.selectNodeContents(link);
      window.getSelection().removeAllRanges();
      window.getSelection().addRange(range);
      notice.textContent = "Clipboard unavailable. Copy the selected number manually.";
    }
    clearTimeout(timer);
    timer = setTimeout(() => { notice.textContent = ""; }, 2300);
  }
  document.addEventListener("click", copy, true);
  document.addEventListener("keydown", copy, true);
})();
