// The "Before you can submit" list: load the repository item after the page shows, since asking Stash can take
// seconds. The server sends the finished <li> (or nothing when there's no GitHub link to check).
(() => {
  for (const list of document.querySelectorAll(".submit-checks__list[data-repository-url]")) {
    const pending = list.querySelector('[data-submit-check="repository"]');
    if (!pending) continue;
    fetch(list.dataset.repositoryUrl, { credentials: "same-origin", headers: { Accept: "text/html" } })
      .then((response) => (response.ok ? response.text() : Promise.reject(response.status)))
      .then((html) => {
        const holder = document.createElement("ul");
        holder.innerHTML = html.trim();
        const item = holder.firstElementChild;
        if (item) pending.replaceWith(item);
        else pending.remove();
        const ready = list.parentElement.querySelector(".submit-checks__ready");
        if (ready && item?.classList.contains("submit-check--todo")) {
          ready.className = "submit-checks__summary";
          ready.textContent = "1 thing to do first. Saving your draft never needs it.";
        }
      })
      .catch(() => {
        const detail = document.createElement("span");
        detail.className = "submit-check__detail";
        detail.textContent = " Couldn't check now; Krater checks it when you submit.";
        pending.querySelector(".submit-check__body")?.append(detail);
      });
  }
})();
