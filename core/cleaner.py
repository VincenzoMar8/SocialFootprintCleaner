"""Motore resiliente di scansione (dry-run) ed eliminazione post condivisi."""

from __future__ import annotations

import random
import threading
import time
from datetime import datetime
from typing import TYPE_CHECKING, Any, Callable

from config import AppConfig
from core.browser import BrowserManager
from core.detector import SessionDetector
from core.models import (
    CleanerReport,
    CleanerStats,
    ItemType,
    PostItem,
    RunMode,
    SafetyAlertType,
    ScanFilter,
    SessionStatus,
    TargetSource,
)
from core.parser import (
    build_item_id,
    detect_share_indicator,
    export_report,
    matches_filter,
    normalize_text_preview,
    parse_facebook_date,
)

if TYPE_CHECKING:
    from playwright.sync_api import Locator, Page

LogCallback = Callable[[str], None]
StatsCallback = Callable[[CleanerStats], None]
ItemCallback = Callable[[PostItem], None]
SafetyCallback = Callable[[SafetyAlertType, str], None]

_JS_EXTRACT_POST_DATA = """
(el, args) => {
  const ownerName = (args && args.ownerName ? args.ownerName : "").trim().toLowerCase();
  const ownerPath = (args && args.ownerPath ? args.ownerPath : "").trim().toLowerCase();

  const cardRect = el.getBoundingClientRect();

  const isVisibleEl = (node) => {
    if (!node || node.nodeType !== 1) return false;
    const style = window.getComputedStyle(node);
    if (style.display === "none" || style.visibility === "hidden" || parseFloat(style.opacity || "1") === 0) {
      return false;
    }
    const r = node.getBoundingClientRect();
    // Ignora nodi sr-only / decoy da 0px o 1px clippati
    if (r.width <= 1.5 || r.height <= 1.5) return false;
    if (style.position === "absolute" && (r.left < -1000 || r.top < -1000)) return false;
    if (style.fontSize === "0px") return false;
    return true;
  };

  const reconstructVisibleText = (root) => {
    if (!root) return "";
    const parts = [];
    const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT, null);
    let node;
    while ((node = walker.nextNode())) {
      const txt = node.nodeValue || "";
      if (!txt.trim()) continue;
      const parent = node.parentElement;
      if (!parent || !isVisibleEl(parent)) continue;
      const range = document.createRange();
      try {
        range.selectNodeContents(node);
        const r = range.getBoundingClientRect();
        if (r.width <= 0.5 || r.height <= 0.5) continue;
        parts.push({ text: txt.replace(/\\s+/g, " "), top: r.top, left: r.left });
      } catch (e) {
        continue;
      }
    }
    if (!parts.length) return "";
    parts.sort((a, b) => {
      const rowDiff = Math.round(a.top / 6) - Math.round(b.top / 6);
      return rowDiff !== 0 ? rowDiff : a.left - b.left;
    });
    return parts.map((p) => p.text).join("").replace(/\\s+/g, " ").trim();
  };

  const normalizePath = (href) => {
    if (!href) return "";
    try {
      const u = new URL(href, location.origin);
      if (u.hostname.includes("l.facebook.com")) return "";
      if (u.pathname === "/profile.php") {
        const id = u.searchParams.get("id");
        return id ? ("/profile.php?id=" + id).toLowerCase() : "";
      }
      return u.pathname.replace(/\\/+$/, "").toLowerCase();
    } catch (e) {
      return "";
    }
  };

  const isCommentLink = (href) => {
    if (!href) return false;
    return href.includes("comment_id=") || href.includes("reply_comment_id=");
  };

  const isNonAuthorHref = (href) => {
    if (!href) return true;
    const h = href.toLowerCase();
    if (h.startsWith("#") || h.startsWith("javascript:")) return true;
    if (isCommentLink(h)) return true;
    const badParts = [
      "/photo", "/photos", "/posts/", "/permalink", "story_fbid=", "/videos/",
      "/reel/", "/watch/", "/hashtag/", "/events/", "/stories/", "/share/",
      "/help/", "/policies/", "l.facebook.com", "/ajax/", "/sharer"
    ];
    return badParts.some((p) => h.includes(p));
  };

  const isInsideComments = (node, actionBarRelTop) => {
    if (!node) return false;
    if (node.closest && node.closest("[role='article']")) {
      const art = node.closest("[role='article']");
      if (art && art !== el && el.contains(art)) return true;
    }
    if (actionBarRelTop !== null) {
      const r = node.getBoundingClientRect();
      if (r.top - cardRect.top >= actionBarRelTop - 2) return true;
    }
    return false;
  };

  const isInsideMessage = (node) => {
    return Boolean(
      node &&
      node.closest &&
      node.closest("div[data-ad-preview='message'], div[data-ad-comet-preview='message']")
    );
  };

  // 1) Individua la barra reazioni/azioni (Mi piace / Commenta / Condividi) per
  //    delimitare la fine del post e l'inizio della sezione commenti.
  //    Nota: soglia relTop > 45 per gestire anche i "post fantasma" molto compatti.
  let actionBarRelTop = null;
  const actionTokens = ["mi piace", "commenta", "condividi", "like", "comment", "share"];
  const actionCandidates = el.querySelectorAll("[role='button'], button");
  for (const b of actionCandidates) {
    if (b.closest("[role='article']") && b.closest("[role='article']") !== el) continue;
    const t = (b.innerText || "").trim().toLowerCase();
    const a = (b.getAttribute("aria-label") || "").trim().toLowerCase();
    if (
      actionTokens.includes(t) ||
      (a && (
        a === "mi piace" ||
        a === "like" ||
        a === "lascia un commento" ||
        a === "leave a comment" ||
        a.startsWith("invia questo") ||
        a.startsWith("send this")
      ))
    ) {
      const relTop = b.getBoundingClientRect().top - cardRect.top;
      if (relTop > 45 && (actionBarRelTop === null || relTop < actionBarRelTop)) {
        actionBarRelTop = relTop;
      }
    }
  }

  // 2) Individua l'header superiore del post (autore del post sulla timeline)
  //    Senza altezza fissa eccessiva (prima 110px) così le schede annidate
  //    subito sotto l'header come le condivisioni di pagine NON vengono saltate!
  let topHeaderBottom = 56;
  let topAuthorEl = null;
  let topHeadingEl = null;
  let topAuthorName = "";
  let topAuthorPath = "";
  const headerLinks = Array.from(el.querySelectorAll("h2 a[href], h3 a[href], h4 a[href], a[role='link'][href]"));
  for (const a of headerLinks) {
    if (isInsideComments(a, actionBarRelTop)) continue;
    if (!isVisibleEl(a)) continue;
    const r = a.getBoundingClientRect();
    const relTop = r.top - cardRect.top;
    if (relTop < -5 || relTop > 65) continue;
    const href = a.getAttribute("href") || "";
    if (isNonAuthorHref(href)) continue;
    const txt = (a.innerText || a.getAttribute("aria-label") || "").replace(/\\s+/g, " ").trim();
    if (!txt || txt.toLowerCase() === "facebook") continue;
    topAuthorEl = a;
    topHeadingEl = a.closest("h2, h3, h4");
    topAuthorName = txt;
    topAuthorPath = normalizePath(href);
    const headerRefRect = topHeadingEl ? topHeadingEl.getBoundingClientRect() : r;
    topHeaderBottom = Math.max(44, (headerRefRect.bottom - cardRect.top) + 12);
    break;
  }

  const isInsideTopHeading = (node) => {
    if (!node) return false;
    if (topAuthorEl && (node === topAuthorEl || topAuthorEl.contains(node))) return true;
    if (topHeadingEl && topHeadingEl.contains(node)) return true;
    return false;
  };

  const effectiveOwnerName = ownerName || topAuthorName.toLowerCase();
  const effectiveOwnerPath = ownerPath || topAuthorPath;

  // 3) Estrai testo pulito dell'header superiore (evitando span decoy "Facebook")
  const headerAriaLabels = [];
  const rootAria = el.getAttribute("aria-label");
  if (rootAria) headerAriaLabels.push(rootAria);
  for (const n of el.querySelectorAll("h2[aria-label], h3[aria-label], h4[aria-label], a[aria-label], [aria-haspopup='menu'][aria-label]")) {
    if (isInsideComments(n, actionBarRelTop)) continue;
    const relTop = n.getBoundingClientRect().top - cardRect.top;
    if (relTop > topHeaderBottom + 24) continue;
    const v = (n.getAttribute("aria-label") || "").trim();
    if (v && v.toLowerCase() !== "facebook" && !headerAriaLabels.includes(v) && headerAriaLabels.length < 8) {
      headerAriaLabels.push(v);
    }
  }

  // Testo visibile dell'area header superiore
  let topHeaderText = "";
  const headingEl = topHeadingEl || el.querySelector("h2, h3, h4");
  if (headingEl && !isInsideComments(headingEl, actionBarRelTop)) {
    topHeaderText = reconstructVisibleText(headingEl) || (headingEl.innerText || "").trim();
  }

  // 4) Estrai candidati timestamp separando SEMPRE l'header superiore (data della TUA
  //    condivisione, es. "31 dicembre 2016, visualizza post") dal blocco incorporato
  //    (data originale del post di terzi, es. "Mercoledì 21 dicembre 2016 alle ore 23:41 ·").
  const topDateCandidates = [];
  const embeddedDateCandidates = [];
  const addDateCand = (val, relTop, source) => {
    const clean = (val || "").replace(/\\s+/g, " ").trim();
    if (!clean || clean.toLowerCase() === "facebook" || clean.length > 90) return;
    const isViewPostAria = /visualizza post|view post/i.test(clean);
    const inTopZone = relTop <= topHeaderBottom + 28;
    const target = (isViewPostAria || inTopZone) ? topDateCandidates : embeddedDateCandidates;
    if (!target.some((c) => c.text === clean)) {
      target.push({
        text: clean,
        relTop: Math.round(relTop),
        source,
        priority: isViewPostAria ? 0 : 1,
      });
    }
  };

  const resolveLabelledBy = (node) => {
    const ids = (node.getAttribute("aria-labelledby") || "").trim();
    if (!ids) return "";
    return ids
      .split(/\\s+/)
      .map((id) => {
        const ref = document.getElementById(id);
        return ref ? (ref.textContent || "").trim() : "";
      })
      .filter(Boolean)
      .join(" ");
  };

  for (const n of el.querySelectorAll("abbr[data-utime], abbr[title], time[datetime], a[href], span[id] a, [role='link'], [aria-labelledby], [aria-label*='visualizza post' i], [aria-label*='view post' i]")) {
    if (isInsideComments(n, actionBarRelTop)) continue;
    const r = n.getBoundingClientRect();
    const relTop = r.top - cardRect.top;
    if (relTop < -10) continue;
    const utime = n.getAttribute("data-utime");
    if (utime && /^\\d{9,11}$/.test(utime)) {
      const d = new Date(parseInt(utime, 10) * 1000);
      addDateCand(d.toISOString().slice(0, 10), relTop, "utime");
    }
    const dtAttr = n.getAttribute("datetime");
    if (dtAttr) addDateCand(dtAttr, relTop, "datetime");
    const titleAttr = n.getAttribute("title");
    if (titleAttr) addDateCand(titleAttr, relTop, "title");
    const ariaAttr = n.getAttribute("aria-label");
    if (ariaAttr && /\\d/.test(ariaAttr)) addDateCand(ariaAttr, relTop, "aria");
    const labelledText = resolveLabelledBy(n);
    if (labelledText && /\\d/.test(labelledText)) addDateCand(labelledText, relTop, "labelledby");
    // Ricostruzione visiva anti-offuscamento (ordina span per posizione x/y)
    if (isVisibleEl(n)) {
      const vis = reconstructVisibleText(n);
      if (vis && vis.length <= 50 && (/\\d/.test(vis) || /ieri|oggi|yesterday|today|adesso|poco fa|just now/i.test(vis))) {
        addDateCand(vis, relTop, "reconstructed");
      }
    }
  }
  // Anche span/div di testo corto nell'header o nel blocco sorgente contenenti un anno o mese
  const dateWordRe = /(\\b(gennaio|febbraio|marzo|aprile|maggio|giugno|luglio|agosto|settembre|ottobre|novembre|dicembre|january|february|march|april|may|june|july|august|september|october|november|december|ieri|oggi|yesterday|today|fa|ago)\\b|\\b\\d{1,2}[\\/\\-]\\d{1,2}[\\/\\-]\\d{2,4}\\b)/i;
  for (const n of el.querySelectorAll("span, a, [aria-label]")) {
    if (isInsideComments(n, actionBarRelTop) || isInsideMessage(n)) continue;
    const r = n.getBoundingClientRect();
    const relTop = r.top - cardRect.top;
    if (relTop < -5) continue;
    const al = (n.getAttribute("aria-label") || "").trim();
    if (al && relTop <= topHeaderBottom + 32 && dateWordRe.test(al)) {
      addDateCand(al, relTop, "top_aria");
    }
    if (n.children.length > 4) continue;
    if (!isVisibleEl(n)) continue;
    const raw = (n.innerText || "").replace(/\\s+/g, " ").trim();
    if (raw && raw.length <= 45 && dateWordRe.test(raw)) {
      addDateCand(raw, relTop, "span");
    }
  }
  const sortCands = (arr) => arr.sort((a, b) => (a.priority - b.priority) || (a.relTop - b.relTop));
  sortCands(topDateCandidates);
  sortCands(embeddedDateCandidates);
  const dateCandidates = topDateCandidates.concat(embeddedDateCandidates);

  // 5) Permalink principale del post (ESCLUDE comment_id e link di commenti!)
  const permalinkSelectors = [
    "a[href*='/posts/']",
    "a[href*='permalink.php']",
    "a[href*='story_fbid=']",
    "a[href*='/videos/']",
    "a[href*='/reel/']",
    "a[href*='/photo']"
  ];
  let permalink = "";
  for (const sel of permalinkSelectors) {
    for (const a of el.querySelectorAll(sel)) {
      if (isInsideComments(a, actionBarRelTop)) continue;
      const href = a.getAttribute("href") || "";
      if (!href || isCommentLink(href)) continue;
      permalink = href.split("&__cft__")[0].split("?__cft__")[0];
      break;
    }
    if (permalink) break;
  }
  if (!permalink) {
    const domId = el.getAttribute("id") || el.getAttribute("aria-posinset") || "";
    permalink = domId && /^\\d+$/.test(domId) ? "pos:" + domId : domId.slice(0, 120);
  }

  // 6) Rileva blocco sorgente incorporato:
  //    - Sotto il contenuto (es. "Author ▸ Group", "Verified Page ✓")
  //    - Sopra il contenuto in un riquadro annidato (es. "Example Page")
  let embeddedSourceLabel = "";
  let embeddedSourceHref = "";
  let hasEmbeddedOtherAuthor = false;

  // 6a) Cerca una riga con separatore di gruppo (▸ / ‣ / ►) fuori dall'header superiore
  const allBlocks = Array.from(el.querySelectorAll("div, span, h2, h3, h4, a"));
  for (const node of allBlocks) {
    if (isInsideComments(node, actionBarRelTop) || isInsideMessage(node) || isInsideTopHeading(node)) continue;
    const relTop = node.getBoundingClientRect().top - cardRect.top;
    if (relTop < topHeaderBottom - 6) continue;
    if (!isVisibleEl(node)) continue;
    const txt = (node.innerText || "").replace(/\\s+/g, " ").trim();
    if (!txt || txt.length > 180 || txt.length < 5) continue;
    if (/[▸‣►]/.test(txt)) {
      embeddedSourceLabel = txt;
      hasEmbeddedOtherAuthor = true;
      break;
    }
  }

  // 6b) Cerca link autore/pagina/gruppo diverso dal proprietario fuori dall'header superiore
  //     Risale fino a 5 livelli locali (senza includere topAuthorEl!) per intercettare
  //     avatar + data + badge verificato su Facebook Comet.
  if (!hasEmbeddedOtherAuthor) {
    const subLinks = Array.from(el.querySelectorAll("a[href]"));
    for (const a of subLinks) {
      if (isInsideComments(a, actionBarRelTop) || isInsideMessage(a) || isInsideTopHeading(a)) continue;
      const r = a.getBoundingClientRect();
      const relTop = r.top - cardRect.top;
      if (relTop < topHeaderBottom - 4) continue;
      if (!isVisibleEl(a)) continue;
      const href = a.getAttribute("href") || "";
      if (isNonAuthorHref(href)) continue;
      const path = normalizePath(href);
      if (!path) continue;
      // Salta se è lo stesso profilo del proprietario
      if (effectiveOwnerPath && path === effectiveOwnerPath) continue;
      const txt = (a.innerText || a.getAttribute("aria-label") || "").replace(/\\s+/g, " ").trim();
      if (!txt || txt.length < 2 || txt.length > 100) continue;
      const lowerTxt = txt.toLowerCase();
      if (lowerTxt === "facebook" || lowerTxt === effectiveOwnerName) continue;
      if (["mi piace", "commenta", "condividi", "altro", "altro...", "see more", "segui", "follow", "iscriviti", "join"].includes(lowerTxt)) continue;

      const inHeading = Boolean(a.closest("h2, h3, h4, strong, b"));
      const isGroupLink = path.startsWith("/groups/");

      // Cerca il contenitore locale della sola sotto-intestazione (max 5 livelli, fermati prima di topAuthorEl)
      let localBox = a.parentElement;
      let hasAvatarNearby = false;
      let hasDateNearby = false;
      let hasVerifiedBadge = false;
      let groupArrowText = "";
      for (let depth = 0; depth < 5 && localBox && localBox !== el; depth++) {
        if (topAuthorEl && localBox.contains(topAuthorEl)) break;
        const boxRect = localBox.getBoundingClientRect();
        if (boxRect.height > 260) break;

        if (!hasAvatarNearby) {
          for (const img of localBox.querySelectorAll("img, svg image")) {
            const ir = img.getBoundingClientRect();
            const sz = Math.max(ir.width, ir.height);
            if (sz >= 20 && sz <= 64) {
              hasAvatarNearby = true;
              break;
            }
          }
        }
        const nearText = (localBox.innerText || "");
        if (!hasDateNearby && (dateWordRe.test(nearText) || /\\b(19|20)\\d{2}\\b/.test(nearText))) {
          hasDateNearby = true;
        }
        if (!hasVerifiedBadge) {
          const badge = localBox.querySelector("[aria-label*='verificat'], [aria-label*='verified'], title");
          if (badge) {
            const btxt = ((badge.getAttribute && badge.getAttribute("aria-label")) || badge.textContent || "").toLowerCase();
            if (btxt.includes("verificat") || btxt.includes("verified")) hasVerifiedBadge = true;
          }
        }
        if (!groupArrowText && /[▸‣►]/.test(nearText) && nearText.length <= 160) {
          groupArrowText = nearText.replace(/\\s+/g, " ").trim().slice(0, 120);
        }
        if (hasAvatarNearby && (hasDateNearby || hasVerifiedBadge)) break;
        localBox = localBox.parentElement;
      }

      if (inHeading || isGroupLink || (hasAvatarNearby && hasDateNearby) || (hasAvatarNearby && hasVerifiedBadge)) {
        embeddedSourceLabel = groupArrowText || txt;
        embeddedSourceHref = path;
        hasEmbeddedOtherAuthor = true;
        break;
      }
    }
  }

  // 7) Estrai anteprima testo pulita (mai "Facebook" decoy!)
  const decoySet = new Set(["facebook", "mi piace", "like", "commenta", "comment", "condividi", "share", "altro...", "altro", "see more"]);
  let preview = "";
  let hasUserMessage = false;
  const msgEl = el.querySelector("div[data-ad-preview='message'], div[data-ad-comet-preview='message']");
  if (msgEl && !isInsideComments(msgEl, actionBarRelTop)) {
    const t = (msgEl.innerText || "").replace(/\\s+/g, " ").trim();
    if (t && !decoySet.has(t.toLowerCase())) {
      preview = t;
      hasUserMessage = true;
    }
  }
  if (!preview && embeddedSourceLabel) {
    preview = "Condiviso da: " + embeddedSourceLabel;
  }
  if (!preview) {
    for (const node of el.querySelectorAll("div[dir='auto'], span[dir='auto']")) {
      if (isInsideComments(node, actionBarRelTop)) continue;
      if (!isVisibleEl(node)) continue;
      const t = (node.innerText || "").replace(/\\s+/g, " ").trim();
      if (!t || t.length < 3 || decoySet.has(t.toLowerCase())) continue;
      preview = t;
      break;
    }
  }

  // 7b) Rileva GIF/media esterni condivisi senza messaggio personale
  //     (es. "MEDIA.GIPHY.COM", "WWW.HILARIOUSGIFS.COM", "I.PINIMG.COM")
  let externalMediaDomain = "";
  if (!hasEmbeddedOtherAuthor && !hasUserMessage) {
    const domainRe = /^(?:[a-z0-9-]+\\.)+[a-z]{2,10}$/i;
    for (const node of el.querySelectorAll("span, div, a")) {
      if (isInsideComments(node, actionBarRelTop) || isInsideTopHeading(node) || isInsideMessage(node)) continue;
      if (node.children.length > 1) continue;
      const relTop = node.getBoundingClientRect().top - cardRect.top;
      if (relTop < topHeaderBottom) continue;
      if (!isVisibleEl(node)) continue;
      const t = (node.innerText || "").replace(/\\s+/g, " ").trim();
      if (!t || t.length < 6 || t.length > 60) continue;
      if (domainRe.test(t) && !t.toLowerCase().endsWith("facebook.com")) {
        externalMediaDomain = t.toUpperCase();
        break;
      }
    }
  }

  const rawText = (el.innerText || "").trim();
  const nonDecoyLines = rawText
    .split(/\\n+/)
    .map((l) => l.trim())
    .filter((l) => l && !decoySet.has(l.toLowerCase()));

  // 8) Rileva "post fantasma" vuoto (es. "ha aggiornato il suo stato." senza testo,
  //    foto, video, link o scheda incorporata tra l'header e la barra azioni).
  const headerProbe = (topHeaderText + " " + nonDecoyLines.slice(0, 3).join(" ")).toLowerCase();
  const isEmptyStatusHeader =
    headerProbe.includes("ha aggiornato il suo stato") ||
    headerProbe.includes("hai aggiornato il tuo stato") ||
    headerProbe.includes("updated their status") ||
    headerProbe.includes("updated his status") ||
    headerProbe.includes("updated her status") ||
    headerProbe.includes("updated your status");

  let isGhostEmptyPost = false;
  if (isEmptyStatusHeader && !hasEmbeddedOtherAuthor) {
    const headerZoneBottom = Math.max(topHeaderBottom + 18, 72);
    let hasContentMedia = false;
    for (const m of el.querySelectorAll("img, video, iframe, svg image")) {
      if (isInsideComments(m, actionBarRelTop)) continue;
      const r = m.getBoundingClientRect();
      const relTop = r.top - cardRect.top;
      if (relTop < headerZoneBottom - 8) continue;
      if (Math.max(r.width, r.height) >= 80) {
        hasContentMedia = true;
        break;
      }
    }

    let hasBodyText = false;
    if (msgEl && !isInsideComments(msgEl, actionBarRelTop)) {
      const mt = (msgEl.innerText || "").trim();
      if (mt.length >= 2 && !decoySet.has(mt.toLowerCase())) hasBodyText = true;
    }
    if (!hasBodyText) {
      const walker = document.createTreeWalker(el, NodeFilter.SHOW_TEXT, null);
      let tnode;
      while ((tnode = walker.nextNode())) {
        const val = (tnode.nodeValue || "").replace(/\\s+/g, " ").trim();
        if (val.length < 2) continue;
        if (val === "·" || val === "•" || decoySet.has(val.toLowerCase())) continue;
        const parent = tnode.parentElement;
        if (!parent || !isVisibleEl(parent)) continue;
        if (isInsideComments(parent, actionBarRelTop) || isInsideTopHeading(parent)) continue;
        const pr = parent.getBoundingClientRect();
        const relTop = pr.top - cardRect.top;
        if (relTop < headerZoneBottom - 4) continue;
        // Ignora la riga del timestamp / privacy o il box "Commenta come..."
        if (/^commenta come|^write a comment/i.test(val)) continue;
        if (dateWordRe.test(val) && val.length <= 40) continue;
        hasBodyText = true;
        break;
      }
    }

    let hasAttachmentLink = false;
    for (const a of el.querySelectorAll("a[href]")) {
      if (isInsideComments(a, actionBarRelTop) || isInsideTopHeading(a)) continue;
      const relTop = a.getBoundingClientRect().top - cardRect.top;
      if (relTop < headerZoneBottom - 4) continue;
      if (!isVisibleEl(a)) continue;
      const href = (a.getAttribute("href") || "").toLowerCase();
      if (!href || href.startsWith("#") || isCommentLink(href)) continue;
      hasAttachmentLink = true;
      break;
    }

    isGhostEmptyPost = !hasContentMedia && !hasBodyText && !hasAttachmentLink;
    if (isGhostEmptyPost) {
      preview = "[Post fantasma] " + (topHeaderText || nonDecoyLines[0] || "stato vuoto");
    }
  }

  return {
    top_header_text: topHeaderText,
    top_author_name: topAuthorName,
    header_aria_labels: headerAriaLabels,
    date_candidates: dateCandidates.slice(0, 8),
    permalink,
    preview,
    embedded_source_label: embeddedSourceLabel,
    embedded_source_href: embeddedSourceHref,
    has_embedded_other_author: hasEmbeddedOtherAuthor,
    external_media_domain: externalMediaDomain,
    is_ghost_empty_post: isGhostEmptyPost,
    clean_header_lines: nonDecoyLines.slice(0, 4).join("\\n"),
    action_bar_rel_top: actionBarRelTop,
    owner_name: effectiveOwnerName,
  };
}
"""

_JS_GET_PROFILE_OWNER = """
() => {
  const h1 = document.querySelector("div[role='main'] h1");
  const name = h1 ? (h1.innerText || "").replace(/\\s+/g, " ").trim() : "";
  const url = new URL(location.href);
  let path = "";
  if (url.pathname === "/profile.php") {
    const id = url.searchParams.get("id");
    path = id ? ("/profile.php?id=" + id).toLowerCase() : "";
  } else if (url.pathname !== "/me" && url.pathname !== "/") {
    path = url.pathname.replace(/\\/+$/, "").toLowerCase();
  }
  return { name, path };
}
"""
_JS_TAG_POST_CARDS_FROM_MENUS = """
(args) => {
  const commentMenuPatterns = args.commentMenuPatterns || [];
  const main = document.querySelector("div[role='main']") || document.body;
  const buttons = Array.from(main.querySelectorAll("[aria-haspopup='menu']"));
  const seenCards = new Set();
  let tagged = 0;

  // Rimuove eventuali tag precedenti
  for (const old of document.querySelectorAll("[data-sfc-post-card]")) {
    old.removeAttribute("data-sfc-post-card");
  }

  for (const btn of buttons) {
    const label = (btn.getAttribute("aria-label") || "").toLowerCase();
    const isCommentMenu = commentMenuPatterns.some((p) => label.includes(p));
    if (isCommentMenu) continue;

    // Priorità ai pulsanti menu con etichetta da post; altrimenti accetta solo se
    // non sta dentro un commento e ha un antenato di dimensione tipo card.
    const looksLikePostMenu =
      label.includes("azioni per questo post") ||
      label.includes("actions for this post") ||
      label.includes("altre opzioni") ||
      label.includes("more options") ||
      label.includes("opzioni") ||
      label.includes("options") ||
      label === "";

    if (!looksLikePostMenu) continue;

    // Risale fino al contenitore del singolo post evitando wrapper enormi
    let node = btn.parentElement;
    let bestCard = null;
    for (let depth = 0; depth < 12 && node && node !== main && node !== document.body; depth++) {
      const rect = node.getBoundingClientRect();
      const textLen = (node.innerText || "").trim().length;
      if (node.getAttribute("aria-posinset")) {
        bestCard = node;
        break;
      }
      if (node.getAttribute("role") === "article") {
        const aria = (node.getAttribute("aria-label") || "").toLowerCase();
        if (!aria.includes("commento") && !aria.includes("comment")) {
          bestCard = node;
          break;
        }
      }
      if (rect.height >= 90 && rect.width >= 300 && textLen >= 15) {
        bestCard = node;
        // Continua un paio di livelli se c'è un wrapper diretto figlio di role=feed
        if (node.parentElement && node.parentElement.getAttribute("role") === "feed") {
          break;
        }
      }
      node = node.parentElement;
    }

    if (!bestCard) continue;
    if (seenCards.has(bestCard)) continue;
    // Evita di taggare un contenitore che contiene già altre card o è dentro una card
    let nested = false;
    for (const existing of seenCards) {
      if (existing.contains(bestCard) || bestCard.contains(existing)) {
        nested = true;
        break;
      }
    }
    if (nested) continue;

    seenCards.add(bestCard);
    if (bestCard.getAttribute("data-sfc-seen") === "1") continue;
    bestCard.setAttribute("data-sfc-post-card", String(tagged));
    tagged += 1;
  }
  return tagged;
}
"""

_JS_DOM_DIAGNOSTICS = """
(selectors) => {
  const counts = {};
  for (const sel of selectors) {
    try {
      counts[sel] = document.querySelectorAll(sel).length;
    } catch (e) {
      counts[sel] = -1;
    }
  }
  const main = document.querySelector("div[role='main']");
  const mainText = main ? (main.innerText || "").trim() : "";
  const bodyText = (document.body.innerText || "").trim();
  const menuButtons = Array.from(
    (main || document.body).querySelectorAll("[aria-haspopup='menu']")
  );
  const sampleLabels = [];
  for (const b of menuButtons) {
    const lbl = (b.getAttribute("aria-label") || "").trim();
    if (lbl && !sampleLabels.includes(lbl)) {
      sampleLabels.push(lbl);
      if (sampleLabels.length >= 10) break;
    }
  }
  const pagelets = Array.from(document.querySelectorAll("[data-pagelet]"))
    .map((el) => el.getAttribute("data-pagelet"))
    .filter(Boolean)
    .slice(0, 12);
  return {
    url: location.href,
    title: document.title,
    counts,
    main_text_length: mainText.length,
    body_text_length: bodyText.length,
    menu_button_count: menuButtons.length,
    sample_menu_labels: sampleLabels,
    pagelets,
  };
}
"""


class FacebookCleanerEngine:
    """Esegue scansione sicura (dry-run) o eliminazione confermata su Facebook.

    Caratteristiche di sicurezza:
    - Esecuzione sempre su browser visibile (non-headless).
    - Protezione post personali: con ``shares_only=True`` (default obbligatorio)
      vengono eliminate SOLO le condivisioni esplicitamente riconosciute; i post
      originali dell'utente e gli elementi ambigui vengono sempre saltati.
    - Pause randomizzate e scroll controllato con rilevamento di stallo.
    - Rilevamento automatico di captcha, rate limit, checkpoint o logout
      improvviso: mette immediatamente in pausa senza tentare alcun bypass.
    """

    def __init__(
        self,
        browser: BrowserManager,
        detector: SessionDetector,
        selectors: dict[str, Any],
        config: AppConfig | None = None,
    ) -> None:
        self.browser = browser
        self.detector = detector
        self.selectors = selectors
        self.config = config or AppConfig()

        self._feed_cfg = selectors["feed"]
        self._actions_cfg = selectors["actions"]
        self._urls = selectors["urls"]
        cls_cfg = selectors["classification"]
        self._shared_patterns = cls_cfg.get("shared_text_patterns", [])
        self._own_post_patterns = cls_cfg.get("own_post_text_patterns", [])
        self._header_share_regexes = cls_cfg.get("header_share_regexes", [])
        self._ghost_status_patterns = cls_cfg.get("ghost_status_patterns", [])
        self._comment_aria_patterns = [
            p.lower() for p in self._feed_cfg.get("comment_aria_patterns", [])
        ]
        self._comment_menu_aria_patterns = [
            p.lower() for p in self._feed_cfg.get("comment_menu_aria_patterns", [])
        ]

    def diagnose_page(self, page: Page, on_log: LogCallback | None = None) -> dict[str, Any]:
        """Ispeziona il DOM corrente e restituisce conteggi diagnostici utili al debug."""
        candidate_selectors = list(
            dict.fromkeys(
                list(self._feed_cfg.get("post_container_selectors", []))
                + list(self._feed_cfg.get("activity_item_selectors", []))
                + ["div[role='main']", "div[role='feed']", "div[aria-posinset]"]
            )
        )
        try:
            info = page.evaluate(_JS_DOM_DIAGNOSTICS, candidate_selectors)
        except Exception as exc:
            info = {"url": page.url or "", "error": str(exc)}

        if on_log:
            if "error" in info:
                on_log(f"[DIAG] Errore diagnostica DOM: {info['error']}")
            else:
                matched_str = ", ".join(
                    f"{sel}={cnt}" for sel, cnt in info.get("counts", {}).items() if cnt
                ) or "nessun selettore ha trovato nodi"
                on_log(f"[DIAG] URL: {info.get('url')}")
                on_log(
                    f"[DIAG] Lunghezza testo main={info.get('main_text_length')} "
                    f"body={info.get('body_text_length')} | pulsanti menu={info.get('menu_button_count')}"
                )
                on_log(f"[DIAG] Conteggi selettori > 0: {matched_str}")
                labels = info.get("sample_menu_labels", [])
                if labels:
                    on_log(f"[DIAG] Esempi aria-label menu: {labels}")
                pagelets = info.get("pagelets", [])
                if pagelets:
                    on_log(f"[DIAG] Pagelet rilevati: {pagelets}")
                # Campione strutturale dei primi 3 post per taratura date/condivisioni
                try:
                    owner_info = self._read_profile_owner(page)
                    on_log(f"[DIAG] Proprietario profilo rilevato: {owner_info}")
                    containers, active_sel = self._collect_containers(
                        page, self._feed_cfg.get("post_container_selectors", [])
                    )
                    if containers:
                        on_log(f"[DIAG] Campione card da '{active_sel}' (prime {min(3, len(containers))}):")
                        for idx, card in enumerate(containers[:3]):
                            data = card.evaluate(_JS_EXTRACT_POST_DATA, owner_info)
                            on_log(
                                f"[DIAG]  #{idx + 1} autore='{data.get('top_author_name')}' "
                                f"| date={data.get('date_candidates', [])[:3]} "
                                f"| embedded='{data.get('embedded_source_label')}' "
                                f"| share={data.get('has_embedded_other_author')} "
                                f"| ext='{data.get('external_media_domain')}' "
                                f"| ghost={data.get('is_ghost_empty_post')} "
                                f"| link='{data.get('permalink')}' "
                                f"| preview='{(data.get('preview') or '')[:60]}'"
                            )
                except Exception as exc:
                    on_log(f"[DIAG] Campione card fallito: {exc}")
        return info

    @staticmethod
    def _read_profile_owner(page: Page) -> dict[str, str]:
        """Legge nome e path URL del proprietario del profilo aperto."""
        try:
            res = page.evaluate(_JS_GET_PROFILE_OWNER)
            return {
                "ownerName": str((res or {}).get("name") or ""),
                "ownerPath": str((res or {}).get("path") or ""),
            }
        except Exception:
            return {"ownerName": "", "ownerPath": ""}

    def run(
        self,
        mode: RunMode,
        source: TargetSource,
        scan_filter: ScanFilter,
        stop_event: threading.Event,
        pause_event: threading.Event,
        export_json: bool = True,
        export_csv: bool = True,
        use_current_page: bool = False,
        shares_only: bool = True,
        on_log: LogCallback | None = None,
        on_stats: StatsCallback | None = None,
        on_item: ItemCallback | None = None,
        on_safety_pause: SafetyCallback | None = None,
    ) -> CleanerReport:
        """Avvia la scansione dry-run o l'eliminazione filtrata.

        Args:
            mode: ``RunMode.DRY_RUN`` (default sicuro) oppure ``RunMode.DELETE``.
            source: ``TargetSource.PROFILE`` o ``TargetSource.ACTIVITY_LOG``.
            scan_filter: Criteri di filtro (intervallo date obbligatorio se DELETE).
            stop_event: Event per interrompere pulitamente il ciclo.
            pause_event: Event; quando impostato mette in pausa l'esecuzione.
            export_json: Esporta report/log JSON al termine.
            export_csv: Esporta report/log CSV al termine.
            use_current_page: Se ``True``, analizza la pagina già aperta nel browser
                senza navigare/ricaricare (utile per navigazione manuale nel Registro attività).
            shares_only: Se ``True`` (default), in modalità DELETE consente solo
                elementi riconosciuti esplicitamente come ``ItemType.SHARE``.
        """
        scan_filter.validate(
            require_date_range=(mode == RunMode.DELETE),
            require_shares_only=(mode == RunMode.DELETE and shares_only),
        )
        started_at = datetime.now().isoformat(timespec="seconds")
        stats = CleanerStats()
        processed_items: list[PostItem] = []
        seen_ids: set[str] = set()
        paused_by_safety = False
        safety_reason = ""
        diagnostics_logged = False

        def log(message: str) -> None:
            if on_log:
                on_log(message)

        def emit_stats() -> None:
            if on_stats:
                on_stats(stats)

        page = self.browser.page
        target_url = (
            self._urls.get("activity_log_posts") or self._urls["activity_log"]
            if source == TargetSource.ACTIVITY_LOG
            else self._urls["profile"]
        )

        mode_label = (
            "DRY-RUN (nessuna eliminazione)"
            if mode == RunMode.DRY_RUN
            else ("ELIMINAZIONE SOLO CONDIVISIONI" if shares_only else "ELIMINAZIONE")
        )
        log(f"Avvio modalità {mode_label} su {source.value}")

        session = self.detector.check_session(page, navigate_if_needed=not use_current_page)
        if session.status != SessionStatus.LOGGED_IN:
            paused_by_safety = True
            safety_reason = f"Sessione non pronta: {session.status.value} ({session.details})"
            log(f"[SICUREZZA] {safety_reason}")
            if on_safety_pause:
                on_safety_pause(session.safety_alert, safety_reason)
            report = CleanerReport(
                mode=mode,
                source=source,
                started_at=started_at,
                finished_at=datetime.now().isoformat(timespec="seconds"),
                stopped_by_user=stop_event.is_set(),
                paused_by_safety=paused_by_safety,
                safety_reason=safety_reason,
                stats=stats,
                items=processed_items,
            )
            return export_report(report, self.config.logs_dir, export_json, export_csv)

        if use_current_page:
            log(f"Uso la pagina già aperta nel browser: {page.url}")
        else:
            log(f"Navigazione verso {target_url}…")
            self.browser.navigate(target_url)
            self._wait_for_spa_render(page, stop_event, log)
            if source == TargetSource.ACTIVITY_LOG:
                self._try_open_activity_posts_section(page, stop_event, log)

        stall_count = 0
        scroll_stuck_count = 0
        older_streak = 0
        reached_before_start_date = False
        early_stop_threshold = max(1, self.config.early_stop_older_streak)
        item_limit = scan_filter.max_items if (scan_filter.max_items and scan_filter.max_items > 0) else None
        max_scrolls = self.config.default_max_scrolls if self.config.default_max_scrolls > 0 else None
        container_selectors = (
            self._feed_cfg.get("activity_item_selectors", [])
            if source == TargetSource.ACTIVITY_LOG
            else self._feed_cfg.get("post_container_selectors", [])
        )
        owner_info = (
            self._read_profile_owner(page)
            if source == TargetSource.PROFILE
            else {"ownerName": "", "ownerPath": ""}
        )
        if owner_info.get("ownerName"):
            log(f"Proprietario profilo rilevato: {owner_info['ownerName']} ({owner_info.get('ownerPath') or 'path n/d'})")

        # Pulisce eventuali marcatori runtime rimasti da esecuzioni precedenti
        try:
            page.evaluate(
                """() => {
                    document.querySelectorAll("[data-sfc-seen], [data-sfc-delete-target]").forEach((n) => {
                        n.removeAttribute("data-sfc-seen");
                        n.removeAttribute("data-sfc-delete-target");
                    });
                }"""
            )
        except Exception:
            pass

        while not stop_event.is_set():
            if not self._wait_if_paused(pause_event, stop_event, log):
                break

            alert, indicator = self.detector.detect_safety_block(page)
            if alert != SafetyAlertType.NONE:
                paused_by_safety = True
                safety_reason = f"Blocco rilevato ({alert.value}): {indicator}"
                log(
                    f"[PAUSA SICUREZZA] {safety_reason}. "
                    "Intervieni manualmente nel browser, poi premi Riprendi oppure Stop."
                )
                pause_event.set()
                if on_safety_pause:
                    on_safety_pause(alert, safety_reason)
                if not self._wait_if_paused(pause_event, stop_event, log):
                    break
                continue

            session_check = self.detector.inspect_current_page(page)
            if session_check.status == SessionStatus.LOGGED_OUT:
                paused_by_safety = True
                safety_reason = "Sessione scaduta o logout rilevato durante l'esecuzione."
                log(f"[PAUSA SICUREZZA] {safety_reason}")
                pause_event.set()
                if on_safety_pause:
                    on_safety_pause(SafetyAlertType.LOGGED_OUT, safety_reason)
                if not self._wait_if_paused(pause_event, stop_event, log):
                    break
                continue

            containers, matched_selector = self._collect_containers(page, container_selectors)
            if not diagnostics_logged:
                if containers:
                    log(
                        f"Selettore attivo: '{matched_selector}' "
                        f"({len(containers)} candidati trovati nel DOM visibile)."
                    )
                else:
                    log(
                        "[AVVISO] Nessun contenitore post individuato al primo tentativo. "
                        "Avvio diagnostica DOM…"
                    )
                    self.diagnose_page(page, on_log=log)
                    if source == TargetSource.ACTIVITY_LOG:
                        log(
                            "[SUGGERIMENTO] Se il Registro attività appare vuoto, naviga manualmente "
                            "nel browser su 'Registro attività → La tua attività su Facebook → Post', "
                            "attiva 'Usa pagina già aperta' e ripeti la scansione."
                        )
                diagnostics_logged = True

            new_found_in_round = 0
            mutated_dom_in_round = False

            for container in containers:
                if stop_event.is_set():
                    break
                if not self._wait_if_paused(pause_event, stop_event, log):
                    break

                if item_limit is not None and mode == RunMode.DRY_RUN and stats.matched >= item_limit:
                    log(f"Limite massimo scansione raggiunto ({item_limit}).")
                    break
                if item_limit is not None and mode == RunMode.DELETE and stats.deleted >= item_limit:
                    log(f"Limite massimo eliminazioni raggiunto ({item_limit}).")
                    break

                # Salta nodi DOM già ispezionati (più sicuro di pos:N che cambia dopo ogni delete!)
                try:
                    already_seen_dom = container.evaluate(
                        "(el) => el.getAttribute('data-sfc-seen') === '1'"
                    )
                    if already_seen_dom:
                        continue
                except Exception:
                    continue

                try:
                    item = self._extract_post_item(container, source, owner_info=owner_info)
                except Exception as exc:
                    stats.errors += 1
                    emit_stats()
                    log(f"[ERRORE] Lettura elemento fallita: {exc}")
                    continue

                if item is None:
                    continue

                has_real_permalink = bool(
                    item.url_or_dom_id and not item.url_or_dom_id.startswith("pos:")
                )
                if has_real_permalink and item.item_id in seen_ids:
                    self._mark_seen(container)
                    continue

                # Segna il nodo DOM reale come già visto così eventuali shift di pos:N
                # dopo un'eliminazione non causano né duplicati né post saltati.
                self._mark_seen(container)
                if has_real_permalink:
                    seen_ids.add(item.item_id)
                new_found_in_round += 1
                stats.scanned += 1

                # Ottimizzazione cronologica: ferma la scansione appena incontriamo
                # una serie consecutiva di post più vecchi di start_date.
                if scan_filter.start_date is not None and item.parsed_date is not None:
                    if item.parsed_date < scan_filter.start_date:
                        older_streak += 1
                    else:
                        older_streak = 0

                is_match, reason = matches_filter(item, scan_filter)
                if not is_match:
                    item.action_taken = "saltato"
                    item.reason = reason
                    stats.skipped += 1
                    processed_items.append(item)
                    if on_item:
                        on_item(item)
                    emit_stats()
                    log(
                        f"[SALTATO] {item.date_raw or 'data n/d'} | {item.item_type.value} | {reason}"
                    )
                    if scan_filter.start_date is not None and older_streak >= early_stop_threshold:
                        reached_before_start_date = True
                        log(
                            f"Raggiunti {older_streak} post consecutivi precedenti al "
                            f"{scan_filter.start_date.isoformat()}. Arresto anticipato."
                        )
                        break
                    continue

                # Doppia barriera di sicurezza: non eliminare MAI post personali reali se shares_only=True
                allowed_types = (
                    (ItemType.SHARE, ItemType.GHOST)
                    if scan_filter.include_ghost_posts
                    else (ItemType.SHARE,)
                )
                if mode == RunMode.DELETE and shares_only and (
                    item.item_type not in allowed_types or not item.share_reason
                ):
                    item.action_taken = "saltato"
                    item.reason = "post personale protetto (non è una condivisione né un post fantasma vuoto)"
                    stats.skipped += 1
                    processed_items.append(item)
                    if on_item:
                        on_item(item)
                    emit_stats()
                    log(f"[PROTETTO] {item.text_preview[:65]} -> post personale")
                    continue

                stats.matched += 1

                if mode == RunMode.DRY_RUN:
                    item.action_taken = "scansionato"
                    detail = f" ({item.share_reason})" if item.share_reason else ""
                    item.reason = f"idoneo (dry-run){detail}"
                    processed_items.append(item)
                    if on_item:
                        on_item(item)
                    emit_stats()
                    log(
                        f"[DRY-RUN] {item.parsed_date.isoformat() if item.parsed_date else item.date_raw or 'data n/d'} "
                        f"| {item.item_type.value}{detail} | {item.text_preview[:70]}"
                    )
                    continue

                # Controllo sicurezza subito prima dell'azione di eliminazione
                alert_pre, ind_pre = self.detector.detect_safety_block(page)
                if alert_pre != SafetyAlertType.NONE:
                    paused_by_safety = True
                    safety_reason = (
                        f"Blocco rilevato prima dell'eliminazione ({alert_pre.value}): {ind_pre}"
                    )
                    log(f"[PAUSA SICUREZZA] {safety_reason}")
                    pause_event.set()
                    if on_safety_pause:
                        on_safety_pause(alert_pre, safety_reason)
                    self._unmark_seen(container)
                    if has_real_permalink:
                        seen_ids.discard(item.item_id)
                    stats.scanned -= 1
                    stats.matched -= 1
                    break

                # Ancora il nodo DOM ESATTO con un attributo univoco e RI-VERIFICA
                # che tipo, anteprima e data coincidano prima di cliccare il menu "..."!
                # Questo elimina definitivamente il rischio di cliccare un post diverso
                # se la lista si è spostata dopo un'eliminazione precedente o uno scroll.
                try:
                    container.evaluate(
                        """(el) => {
                            document.querySelectorAll("[data-sfc-delete-target]").forEach((n) => n.removeAttribute("data-sfc-delete-target"));
                            el.setAttribute("data-sfc-delete-target", "active");
                        }"""
                    )
                except Exception as exc:
                    item.action_taken = "errore"
                    item.reason = f"errore_marcatura_dom: {exc}"
                    stats.errors += 1
                    processed_items.append(item)
                    if on_item:
                        on_item(item)
                    emit_stats()
                    continue

                target = page.locator("[data-sfc-delete-target='active']").first
                verified = self._extract_post_item(target, source, owner_info=owner_info)
                verify_ok = (
                    verified is not None
                    and verified.item_type == item.item_type
                    and verified.text_preview == item.text_preview
                    and verified.parsed_date == item.parsed_date
                    and matches_filter(verified, scan_filter)[0]
                    and (
                        not shares_only
                        or (verified.item_type in allowed_types and bool(verified.share_reason))
                    )
                )
                if not verify_ok:
                    self._clear_delete_target(page)
                    item.action_taken = "saltato"
                    item.reason = "sicurezza: elemento cambiato nel DOM prima dell'eliminazione"
                    stats.skipped += 1
                    processed_items.append(item)
                    if on_item:
                        on_item(item)
                    emit_stats()
                    log(
                        f"[SICUREZZA] Verifica pre-click fallita su '{item.text_preview[:50]}' "
                        f"({item.parsed_date}) -> annullato, rileggo il DOM."
                    )
                    mutated_dom_in_round = True
                    break

                ok, action_msg = self._delete_single_item(
                    page,
                    target,
                    stop_event,
                    verify_before_click=lambda: self._verify_pinned_target(
                        target, item, source, owner_info, scan_filter, shares_only, allowed_types
                    ),
                )
                self._clear_delete_target(page)
                if ok:
                    item.action_taken = "eliminato"
                    item.reason = action_msg
                    stats.deleted += 1
                    progress = f"{stats.deleted}/{item_limit}" if item_limit is not None else f"#{stats.deleted}"
                    log(
                        f"[ELIMINATO] ({progress}) "
                        f"{item.parsed_date.isoformat() if item.parsed_date else item.date_raw or 'data n/d'} "
                        f"| {item.item_type.value} ({item.share_reason}) | {action_msg}"
                    )
                    processed_items.append(item)
                    if on_item:
                        on_item(item)
                    emit_stats()
                    self._sleep_random(
                        self.config.delays.post_delete_min_s,
                        self.config.delays.post_delete_max_s,
                        stop_event,
                    )
                    # Dopo un'eliminazione il DOM della timeline scorre verso l'alto:
                    # interrompiamo subito il ciclo for sugli indici nth(i) e rileggiamo
                    # i contenitori aggiornati SENZA scorrere inutilmente.
                    mutated_dom_in_round = True
                    break
                else:
                    if action_msg.startswith(("menu_non_trovato", "verifica_pre_click_fallita")):
                        item.action_taken = "saltato"
                        stats.skipped += 1
                    else:
                        item.action_taken = "errore"
                        stats.errors += 1
                    item.reason = action_msg
                    processed_items.append(item)
                    if on_item:
                        on_item(item)
                    emit_stats()
                    log(f"[{item.action_taken.upper()}] {item.text_preview[:60]} -> {action_msg}")

            if reached_before_start_date:
                break
            if item_limit is not None and mode == RunMode.DRY_RUN and stats.matched >= item_limit:
                break
            if item_limit is not None and mode == RunMode.DELETE and stats.deleted >= item_limit:
                break
            if stop_event.is_set():
                break

            # Se abbiamo appena eliminato un post (DOM cambiato), rileggiamo subito
            # la vista corrente prima di decidere se fare un altro scroll.
            if mutated_dom_in_round:
                stall_count = 0
                scroll_stuck_count = 0
                continue

            if new_found_in_round == 0:
                stall_count += 1
                if stall_count >= self.config.max_stall_scrolls and scroll_stuck_count >= 2:
                    log("Fine feed raggiunta: nessun nuovo post e lo scroll non avanza più.")
                    break
                if stall_count >= self.config.max_stall_scrolls * 2:
                    log("Nessun nuovo post trovato dopo ripetuti scroll. Arresto ciclo.")
                    break
            else:
                stall_count = 0

            if max_scrolls is not None and stats.scrolls >= max_scrolls:
                log(f"Numero massimo di scroll raggiunto ({max_scrolls}).")
                break

            before_scroll = self._get_scroll_state(page)
            stats.scrolls += 1
            emit_stats()
            self._controlled_scroll(page)
            self._sleep_random(
                self.config.delays.scroll_min_s,
                self.config.delays.scroll_max_s,
                stop_event,
            )
            after_scroll = self._get_scroll_state(page)
            if before_scroll and after_scroll:
                moved = (
                    after_scroll["scrollY"] > before_scroll["scrollY"] + 5
                    or after_scroll["scrollHeight"] > before_scroll["scrollHeight"] + 5
                )
                if moved:
                    scroll_stuck_count = 0
                else:
                    scroll_stuck_count += 1
                    if scroll_stuck_count >= 3 and new_found_in_round == 0:
                        log("Impossibile scorrere ulteriormente: fine del profilo raggiunta.")
                        break

        report = CleanerReport(
            mode=mode,
            source=source,
            started_at=started_at,
            finished_at=datetime.now().isoformat(timespec="seconds"),
            stopped_by_user=stop_event.is_set(),
            paused_by_safety=paused_by_safety,
            safety_reason=safety_reason,
            stats=stats,
            items=processed_items,
        )
        export_report(report, self.config.logs_dir, export_json, export_csv)
        log(
            f"Completato. Scansionati: {stats.scanned} | Idonei: {stats.matched} | "
            f"Eliminati: {stats.deleted} | Saltati: {stats.skipped} | Errori: {stats.errors}"
        )
        if report.exported_json_path:
            log(f"Report JSON salvato: {report.exported_json_path}")
        if report.exported_csv_path:
            log(f"Report CSV salvato: {report.exported_csv_path}")
        return report

    def _wait_for_spa_render(
        self,
        page: Page,
        stop_event: threading.Event,
        log: LogCallback,
        timeout_s: float = 12.0,
    ) -> None:
        """Attende che la SPA React di Facebook popoli il contenuto principale."""
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline and not stop_event.is_set():
            try:
                ready = page.evaluate(
                    """() => {
                        const main = document.querySelector("div[role='main']");
                        const txt = main ? (main.innerText || "").trim().length : 0;
                        const cards = document.querySelectorAll(
                            "div[aria-posinset], div[role='feed'] > div, div[role='article']"
                        ).length;
                        return cards > 0 || txt > 250;
                    }"""
                )
                if ready:
                    break
            except Exception:
                pass
            stop_event.wait(0.8)

        # Breve pausa aggiuntiva per completare l'hydration dei menu
        self._sleep_random(
            self.config.delays.scroll_min_s * 0.7,
            self.config.delays.scroll_max_s * 0.7,
            stop_event,
        )
        try:
            text_len = page.evaluate("() => (document.body.innerText || '').trim().length")
            if text_len < 100:
                log(
                    "[AVVISO] La pagina sembra quasi vuota dopo il caricamento. "
                    "Controlla la finestra del browser."
                )
        except Exception:
            pass

    def _try_open_activity_posts_section(
        self,
        page: Page,
        stop_event: threading.Event,
        log: LogCallback,
    ) -> None:
        """Tenta di aprire automaticamente la sezione 'Post' nel Registro attività."""
        labels = self._feed_cfg.get("activity_log_navigation_texts", [])
        if not labels:
            return
        clicked_any = False
        for label in labels:
            if stop_event.is_set():
                return
            for role in ("link", "button", "menuitem", "tab"):
                try:
                    loc = page.get_by_role(role, name=label, exact=False).first
                    if loc.count() > 0 and loc.is_visible(timeout=500):
                        # Evita di cliccare di nuovo se è già presente un elenco di elementi
                        loc.click(timeout=3000)
                        log(f"Registro attività: selezionata voce '{label}'.")
                        clicked_any = True
                        self._sleep_random(1.2, 2.2, stop_event)
                        break
                except Exception:
                    continue
            if clicked_any and label.lower() in ("post", "posts", "i tuoi post", "your posts", "gestisci post", "manage posts"):
                break

    def _collect_containers(
        self,
        page: Page,
        selectors: list[str],
    ) -> tuple[list[Locator], str]:
        """Raccoglie tutti i contenitori post non ancora ispezionati (senza limite fisso a 40).

        Salta i nodi già marcati ``data-sfc-seen='1'`` e i commenti annidati.
        Se un selettore contiene già nodi visti (es. in attesa che lo scroll carichi
        nuovi post), non ripiega su selettori più larghi per evitare duplicati.
        """
        # 1) Prova tutti i selettori CSS configurati scegliendo il primo valido
        for sel in selectors:
            try:
                loc = page.locator(sel)
                count = loc.count()
                if count == 0:
                    continue
                candidates: list[Locator] = []
                saw_already_seen = False
                for idx in range(count):
                    node = loc.nth(idx)
                    try:
                        if node.get_attribute("data-sfc-seen", timeout=200) == "1":
                            saw_already_seen = True
                            continue
                    except Exception:
                        continue
                    if self._is_comment_container(node):
                        continue
                    try:
                        txt = node.inner_text(timeout=350).strip()
                    except Exception:
                        continue
                    if len(txt) < 15:
                        continue
                    candidates.append(node)
                if candidates or saw_already_seen:
                    return candidates, sel
            except Exception:
                continue

        # 2) Fallback intelligente: risali dai pulsanti menu "..." (aria-haspopup='menu')
        try:
            tagged_count = page.evaluate(
                _JS_TAG_POST_CARDS_FROM_MENUS,
                {"commentMenuPatterns": self._comment_menu_aria_patterns},
            )
            if tagged_count and tagged_count > 0:
                loc = page.locator("[data-sfc-post-card]")
                total = loc.count()
                return (
                    [loc.nth(i) for i in range(total)],
                    "fallback:menu-card",
                )
        except Exception:
            pass

        return [], ""

    def _is_comment_container(self, container: Locator) -> bool:
        """Restituisce ``True`` se il nodo è un commento/risposta annidata e non un post."""
        try:
            aria = (container.get_attribute("aria-label") or "").strip().lower()
            if aria and any(pat in aria for pat in self._comment_aria_patterns):
                return True
            # Un role='article' annidato dentro un altro role='article' è un commento
            is_nested = container.evaluate(
                "(el) => Boolean(el.parentElement && el.parentElement.closest(\"[role='article']\"))"
            )
            return bool(is_nested)
        except Exception:
            return False

    def _extract_post_item(
        self,
        container: Locator,
        source: TargetSource,
        owner_info: dict[str, str] | None = None,
    ) -> PostItem | None:
        """Estrae data, anteprima pulita, sorgente incorporata, tipo e permalink."""
        try:
            data = container.evaluate(_JS_EXTRACT_POST_DATA, owner_info or {"ownerName": "", "ownerPath": ""})
        except Exception:
            return None

        if not isinstance(data, dict):
            return None

        clean_header_lines = str(data.get("clean_header_lines") or "").strip()
        top_header_text = str(data.get("top_header_text") or "").strip()
        preview_raw = str(data.get("preview") or "").strip()
        embedded_source_label = str(data.get("embedded_source_label") or "").strip()
        has_embedded_other_author = bool(data.get("has_embedded_other_author"))
        external_media_domain = str(data.get("external_media_domain") or "").strip()
        is_ghost_empty_post = bool(data.get("is_ghost_empty_post"))
        aria_labels = [str(x) for x in (data.get("header_aria_labels") or []) if x]

        # Se la card non ha alcun testo significativo né sorgente incorporata, scartala
        if not preview_raw and not clean_header_lines and not embedded_source_label and not external_media_domain:
            return None

        text_preview = normalize_text_preview(preview_raw or clean_header_lines)

        # Risoluzione data dando priorità ai candidati nell'header superiore
        date_raw = ""
        parsed_date = None
        for cand in data.get("date_candidates") or []:
            cand_text = str(cand.get("text") or "").strip() if isinstance(cand, dict) else str(cand).strip()
            if not cand_text:
                continue
            parsed = parse_facebook_date(cand_text)
            if parsed is not None:
                date_raw = cand_text
                parsed_date = parsed
                break

        if parsed_date is None and clean_header_lines:
            for line in clean_header_lines.splitlines():
                parsed = parse_facebook_date(line.strip())
                if parsed is not None:
                    date_raw = line.strip()
                    parsed_date = parsed
                    break

        url_or_dom_id = str(data.get("permalink") or "").strip()

        header_for_cls = top_header_text or clean_header_lines
        item_type, share_reason = detect_share_indicator(
            header_for_cls,
            shared_patterns=self._shared_patterns,
            header_regexes=self._header_share_regexes,
            own_post_patterns=self._own_post_patterns,
            aria_labels=aria_labels,
            has_embedded_post=has_embedded_other_author,
            embedded_source_label=embedded_source_label,
            is_ghost_empty_post=is_ghost_empty_post,
            ghost_status_patterns=self._ghost_status_patterns,
            external_media_domain=external_media_domain,
        )
        effective_share_reason = (
            share_reason if item_type in (ItemType.SHARE, ItemType.GHOST) else ""
        )
        item_id = build_item_id(url_or_dom_id, date_raw, text_preview)

        return PostItem(
            item_id=item_id,
            item_type=item_type,
            date_raw=date_raw,
            parsed_date=parsed_date,
            text_preview=text_preview,
            url_or_dom_id=url_or_dom_id,
            source=source,
            share_reason=effective_share_reason,
        )

    @staticmethod
    def _mark_seen(container: Locator) -> None:
        """Segna un nodo DOM come già ispezionato durante il run corrente."""
        try:
            container.evaluate("(el) => el.setAttribute('data-sfc-seen', '1')")
        except Exception:
            pass

    @staticmethod
    def _unmark_seen(container: Locator) -> None:
        """Rimuove il marcatore visto da un nodo DOM (es. pausa sicurezza)."""
        try:
            container.evaluate("(el) => el.removeAttribute('data-sfc-seen')")
        except Exception:
            pass

    @staticmethod
    def _clear_delete_target(page: Page) -> None:
        """Rimuove l'attributo temporaneo dal target di eliminazione."""
        try:
            page.evaluate(
                "() => document.querySelectorAll('[data-sfc-delete-target]').forEach((n) => n.removeAttribute('data-sfc-delete-target'))"
            )
        except Exception:
            pass

    def _verify_pinned_target(
        self,
        target: Locator,
        expected: PostItem,
        source: TargetSource,
        owner_info: dict[str, str],
        scan_filter: ScanFilter,
        shares_only: bool,
        allowed_types: tuple[ItemType, ...],
    ) -> bool:
        """Ricontrolla il nodo DOM ancorato subito dopo lo scroll e prima del click sul menu."""
        try:
            current = self._extract_post_item(target, source, owner_info=owner_info)
        except Exception:
            return False
        if current is None:
            return False
        if current.item_type != expected.item_type:
            return False
        if current.text_preview != expected.text_preview:
            return False
        if current.parsed_date != expected.parsed_date:
            return False
        if not matches_filter(current, scan_filter)[0]:
            return False
        if shares_only and (current.item_type not in allowed_types or not current.share_reason):
            return False
        return True

    def _delete_single_item(
        self,
        page: Page,
        container: Locator,
        stop_event: threading.Event,
        verify_before_click: Callable[[], bool] | None = None,
    ) -> tuple[bool, str]:
        """Apre il menu contestuale di un post condiviso e seleziona Cestino/Elimina."""
        try:
            container.scroll_into_view_if_needed(timeout=4000)
        except Exception:
            pass

        self._sleep_random(
            self.config.delays.action_min_s * 0.5,
            self.config.delays.action_max_s * 0.5,
            stop_event,
        )
        if stop_event.is_set():
            return False, "interrotto_dall_utente"

        # Ri-verifica subito DOPO scroll_into_view_if_needed e pausa, prima del click!
        if verify_before_click is not None and not verify_before_click():
            return False, "verifica_pre_click_fallita: elemento mutato o fuori filtro"

        # 1) Trova il pulsante menu del post (escludendo i menu dei commenti)
        menu_btn = self._find_post_menu_button(container)
        if menu_btn is None:
            return False, "menu_non_trovato: pulsante azioni '...' del post non individuato"

        try:
            menu_btn.click(timeout=4000)
        except Exception as exc:
            return False, f"errore_click_menu: {exc}"

        self._sleep_random(
            self.config.delays.action_min_s * 0.7,
            self.config.delays.action_max_s * 0.7,
            stop_event,
        )

        # 2) Cerca "Sposta nel cestino" (preferito) oppure "Elimina"
        ordered_texts = list(self._actions_cfg.get("trash_menu_texts", [])) + list(
            self._actions_cfg.get("delete_menu_texts", [])
        )
        chosen_label = self._click_menu_option(page, ordered_texts)
        if not chosen_label:
            try:
                page.keyboard.press("Escape")
            except Exception:
                pass
            return False, "menu_non_trovato: voce 'Sposta nel cestino'/'Elimina' assente"

        self._sleep_random(
            self.config.delays.action_min_s * 0.8,
            self.config.delays.action_max_s * 0.8,
            stop_event,
        )

        confirm_texts = self._actions_cfg.get("confirm_button_texts", [])
        dialog_selectors = self._actions_cfg.get("confirm_dialog_selectors", ["div[role='dialog']"])
        confirmed = self._confirm_modal_if_present(page, dialog_selectors, confirm_texts)
        if confirmed:
            return True, f"{chosen_label} -> confermato ({confirmed})"

        return True, f"{chosen_label} (senza modale secondaria)"

    def _find_post_menu_button(self, container: Locator) -> Locator | None:
        """Individua il pulsante ``...`` del post ignorando i menu dei commenti."""
        for sel in self._feed_cfg.get("action_menu_button_selectors", []):
            try:
                candidates = container.locator(sel)
                count = min(candidates.count(), 5)
                for idx in range(count):
                    btn = candidates.nth(idx)
                    if not btn.is_visible(timeout=400):
                        continue
                    aria = (btn.get_attribute("aria-label") or "").lower()
                    if any(pat in aria for pat in self._comment_menu_aria_patterns):
                        continue
                    return btn
            except Exception:
                continue
        return None

    def _click_menu_option(self, page: Page, labels: list[str]) -> str:
        """Clicca la prima voce di menu visibile corrispondente alle etichette date."""
        for label in labels:
            for role in ("menuitem", "button"):
                try:
                    loc = page.get_by_role(role, name=label, exact=False).first
                    if loc.count() > 0 and loc.is_visible(timeout=500):
                        loc.click(timeout=4000)
                        return label
                except Exception:
                    continue
            try:
                loc = page.locator(f"div[role='menu'] :text-is('{label}')").first
                if loc.count() > 0 and loc.is_visible(timeout=400):
                    loc.click(timeout=4000)
                    return label
            except Exception:
                continue
        return ""

    def _confirm_modal_if_present(
        self,
        page: Page,
        dialog_selectors: list[str],
        confirm_texts: list[str],
    ) -> str:
        """Se compare un dialog di conferma Facebook, clicca il pulsante di conferma."""
        for d_sel in dialog_selectors:
            try:
                dialog = page.locator(d_sel).last
                if dialog.count() == 0 or not dialog.is_visible(timeout=800):
                    continue
                for text in confirm_texts:
                    btn = dialog.get_by_role("button", name=text, exact=False).first
                    if btn.count() > 0 and btn.is_visible(timeout=500):
                        btn.click(timeout=4000)
                        return text
            except Exception:
                continue
        return ""

    @staticmethod
    def _get_scroll_state(page: Page) -> dict[str, int] | None:
        """Legge posizione verticale e altezza totale della pagina per rilevare la fine feed."""
        try:
            res = page.evaluate(
                "() => ({ scrollY: Math.round(window.scrollY || window.pageYOffset || 0), scrollHeight: Math.round(document.documentElement.scrollHeight || document.body.scrollHeight || 0) })"
            )
            if isinstance(res, dict):
                return {
                    "scrollY": int(res.get("scrollY", 0)),
                    "scrollHeight": int(res.get("scrollHeight", 0)),
                }
        except Exception:
            pass
        return None

    @staticmethod
    def _controlled_scroll(page: Page) -> None:
        """Esegue uno scroll verticale graduale e controllato."""
        scroll_amount = random.randint(700, 1100)
        try:
            page.evaluate(f"window.scrollBy({{top: {scroll_amount}, behavior: 'smooth'}});")
        except Exception:
            page.keyboard.press("PageDown")

    def _sleep_random(
        self,
        min_s: float,
        max_s: float,
        stop_event: threading.Event,
    ) -> None:
        """Pausa randomizzata interrompibile immediatamente da ``stop_event``."""
        low = max(0.05, min(min_s, max_s))
        high = max(low, max_s)
        stop_event.wait(random.uniform(low, high))

    @staticmethod
    def _wait_if_paused(
        pause_event: threading.Event,
        stop_event: threading.Event,
        log: LogCallback,
    ) -> bool:
        """Resta in attesa finché ``pause_event`` è attivo."""
        if not pause_event.is_set():
            return not stop_event.is_set()

        log("Automazione in pausa. Premi 'Riprendi' per continuare o 'Stop' per terminare.")
        while pause_event.is_set() and not stop_event.is_set():
            time.sleep(0.25)

        if stop_event.is_set():
            return False
        log("Automazione ripresa.")
        return True
