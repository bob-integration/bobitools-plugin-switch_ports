// SPDX-License-Identifier: GPL-3.0-or-later
// Pilotage de switch — outil Bobi.Tools (runtime=docker). L'UI est servie par l'app ; la
// logique tourne dans le conteneur (NX-API ou simulateur), atteint via ctx.api(...) que
// l'app proxifie. Les actions (admin/VLAN/PTP) sont des POST → journalisées en audit côté app.
window.BTTools = window.BTTools || {};
window.BTTools.switch_ports = (function () {
    let EL = null, CTX = null;
    let switches = [], curId = null, tab = "ports";
    let ports = [], caps = { ptp_supported: false, poe_supported: false }, formMode = null, slotsExtra = 0;
    let portMode = "face", selPort = null, model = "", osVer = "", modelKey = "", hasImage = false;
    // Pile (stack) : membres lus par le pilote, et — pendant le rendu d'UN membre — le sous-ensemble
    // de ports à dessiner. `ports` reste la liste COMPLÈTE : les cases désignent un port par son
    // rang dans cette liste (data-i), qui ne doit pas changer d'un membre à l'autre.
    let stack = [], facePorts = null, sansLegende = false;
    const vuePorts = () => facePorts || ports;
    let lowLabel = "10/25G", highLabel = "100G", portBlocks = [], portTypes = [];
    let view = "dashboard", vendor = "", capsList = [];
    let lastUpdate = 0, listTimer = null, liveTimer = null, liveInFlight = false;
    const portsBySwitch = {};   // sid -> snapshot {ports, caps, model…} pour stale-while-revalidate
    let dashSearch = "", dashVendor = "", dashReach = "", dash2110 = "";
    let dashSort = "", dashDir = 1;     // colonne de tri du Parc + sens (1 asc, -1 desc)
    const VENDOR_LABEL = { cisco_nxos: "Cisco NX-OS", mikrotik_ros: "MikroTik RouterOS", mikrotik_swos: "MikroTik SwOS", sim: "Simulé", nxapi: "Cisco NX-OS", ros_rest: "MikroTik RouterOS", cisco_ios: "Cisco Catalyst", ios_ssh: "Cisco Catalyst", snmp: "SNMP", snmp_generic: "SNMP", netgear: "Netgear", netgear_ssh: "Netgear" };
    const vlabel = (t) => VENDOR_LABEL[t] || t || "?";

    const esc = (s) => String(s == null ? "" : s)
        .replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
    const $ = (sel) => EL.querySelector(sel);
    const cur = () => switches.find((s) => s.id === curId);

    // i18n des NOUVELLES chaînes (cf. plugins/switch_ports/i18n/*.json) : traduit les éléments
    // tagués data-i18n / data-i18n-title du HTML statique au montage ; l'existant en dur n'est
    // pas touché. Les chaînes construites en JS utilisent tr(...) directement.
    const tr = (key) => (CTX && CTX.t) ? CTX.t(key) : key;
    function applyStaticI18n() {
        EL.querySelectorAll("[data-i18n]").forEach((el) => {
            const v = tr(el.dataset.i18n); if (v && v !== el.dataset.i18n) el.textContent = v;
        });
        EL.querySelectorAll("[data-i18n-title]").forEach((el) => {
            const v = tr(el.dataset.i18nTitle); if (v && v !== el.dataset.i18nTitle) el.title = v;
        });
    }

    // Encart d'aide : si l'erreur du backend porte des `commands` (NX-API non activée…),
    // on affiche le message + les commandes à taper sur le switch + un bouton « Copier ».
    function apiHelpBox(d) {
        const cmds = (d.commands || []).join("\n");
        return '<div class="sw-help">' +
            '<div class="sw-help-msg">⚠ ' + esc(d.error || "Échec de connexion") + "</div>" +
            (d.hint ? '<div class="sw-help-hint">' + esc(d.hint) + "</div>" : "") +
            (cmds ? '<pre class="sw-help-cmds">' + esc(cmds) + "</pre>" : "") +
            '<div class="sw-help-actions">' +
            (cmds ? '<button class="btn btn-green sw-help-ssh" type="button">⚡ Activer la NX-API via SSH</button>' : "") +
            (cmds ? '<button class="btn sw-help-copy" type="button">Copier les commandes</button>' : "") +
            '<button class="btn sw-help-retry" type="button">Réessayer</button></div></div>';
    }

    // Affiche une erreur d'API dans la zone de contenu : encart d'aide si commandes
    // fournies (ex. activer la NX-API), sinon message simple.
    function renderApiError(e) {
        const d = (e && e.data) || {};
        const host = $("#sw-content");
        if (d.commands && d.commands.length) {
            host.innerHTML = apiHelpBox(d);
            const cmds = d.commands.join("\n");
            const copy = host.querySelector(".sw-help-copy");
            if (copy) copy.onclick = () => (window.copierTexte ? window.copierTexte(cmds) : Promise.resolve(false))
                .then((ok) => CTX.toast(ok ? "Commandes copiées" : "Copie impossible", ok ? "info" : "error"));
            const retry = host.querySelector(".sw-help-retry");
            if (retry) retry.onclick = () => loadCurrent();
            const ssh = host.querySelector(".sw-help-ssh");
            if (ssh) ssh.onclick = () => enableNxapi(ssh);
        } else {
            host.innerHTML = '<div class="sw-empty" style="color:var(--status-stopped-fg)">Erreur : ' + esc(e.message) + "</div>";
        }
    }

    // ── Inventaire ───────────────────────────────────────────
    async function loadSwitches(selectId) {
        try { switches = await CTX.api("switches"); } catch (e) { switches = []; CTX.toast(e.message, "error"); }
        const sel = $("#sw-select");
        sel.innerHTML = switches.length
            ? switches.map((s) => '<option value="' + s.id + '">' + esc(s.name) +
                " (" + esc(vlabel(s.transport)) + ")</option>").join("")
            : '<option value="">— aucun switch —</option>';
        if (selectId && switches.some((s) => s.id === selectId)) curId = selectId;
        else if (view === "switch" && !(curId && switches.some((s) => s.id === curId))) curId = switches[0] ? switches[0].id : null;
        if (curId) sel.value = curId;
        toggleInventoryButtons();
        renderCurrentView();
    }

    function renderCurrentView() {
        setActiveTool(null);
        if (view === "dashboard") { renderDashboard(); return; }
        $("#sw-tabs").hidden = true;
        if (curId) loadCurrent();
        else $("#sw-content").innerHTML = '<div class="sw-empty">Aucun switch — utilisez « + Ajouter ».</div>';
    }
    function showDashboard() { stopPolling(); hideForm(); view = "dashboard"; loadSwitches(); }
    function openSwitch(id) { if (!id) return; hideForm(); setActiveTool(null); view = "switch"; curId = id; $("#sw-select").value = id; toggleInventoryButtons(); $("#sw-tabs").hidden = true; loadCurrent(); }

    // ── Vue d'ensemble du parc (accueil) ──
    function filteredSwitches() {
        const q = dashSearch.trim().toLowerCase();
        return switches.filter((s) => {
            if (dashVendor && s.transport !== dashVendor) return false;
            if (dash2110 === "yes" && !s.is_2110) return false;
            if (dash2110 === "no" && s.is_2110) return false;
            if (!q) return true;
            return [s.name, s.host, s.location, s.room, s.rack, String(s.site == null ? "" : s.site)]
                .some((v) => String(v || "").toLowerCase().includes(q));
        });
    }
    async function renderDashboard() {
        $("#sw-tabs").hidden = true;
        const host = $("#sw-content");
        if (!host.querySelector(".dash-tbl")) host.innerHTML = '<div class="meta">Chargement du parc…</div>';
        let status = {};
        try { status = await CTX.api("status"); } catch (e) { }
        const vendors = [...new Set(switches.map((s) => s.transport))];
        const venOpts = '<option value="">Tous vendeurs</option>' +
            vendors.map((v) => '<option value="' + v + '"' + (dashVendor === v ? " selected" : "") + ">" + esc(vlabel(v)) + "</option>").join("");
        // Tri : valeur comparable d'un switch pour la colonne `k`.
        const sortVal = (s, k) => {
            switch (k) {
                case "vsm":    return s.vsm_index == null ? Infinity : s.vsm_index;
                case "status": { const r = (status[s.id] || {}).reachable; return r === true ? 0 : r === false ? 1 : 2; }
                case "name":   return (s.name || "").toLowerCase();
                case "vendor": return vlabel(s.transport).toLowerCase();
                case "host":   return (s.host || "").toLowerCase();
                case "site":   return (s.site == null || s.site === "") ? Infinity : Number(s.site);
                case "p2110":  return s.is_2110 ? 1 : 0;
                case "place":  return [s.location, s.room, s.rack, s.unit].filter(Boolean).join(" ").toLowerCase();
                default:       return 0;
            }
        };
        // Lignes pour les filtres + tri courants. Isolé du shell pour RE-PEINDRE le seul <tbody>
        // à la frappe (sinon reconstruire la barre fait perdre le focus du champ de recherche).
        const rowsHtml = () => {
            let list = filteredSwitches();
            if (dashReach) list = list.filter((s) => {
                const st = status[s.id]; const r = st ? st.reachable : null;
                return dashReach === "up" ? r === true : r === false;
            });
            if (dashSort) list = list.slice().sort((a, b) => {
                const va = sortVal(a, dashSort), vb = sortVal(b, dashSort);
                return (va < vb ? -1 : va > vb ? 1 : 0) * dashDir;
            });
            const rows = list.map((s) => {
                const st = status[s.id], r = st ? st.reachable : null;
                const pill = r === true ? '<span class="dash-pill up">joignable</span>'
                    : r === false ? '<span class="dash-pill down">injoignable</span>'
                    : '<span class="dash-pill unk">—</span>';
                const place = [s.location, s.room, s.rack, s.unit].filter(Boolean).map(esc).join(" · ") || '<span class="muted">—</span>';
                const n = s.vsm_index, base = n != null ? n * 100 : null;
                const vsm = n != null
                    ? '<span class="vsm-badge" title="Vu par le VSM comme le switch ' + n +
                      ' — ports ' + (base + 1) + "–" + (base + 99) + '">' + n + "</span>"
                    : '<span class="muted">—</span>';
                const p2110 = s.is_2110
                    ? '<span class="dash-pill dash-2110" title="' + esc(tr("plugin.switch_ports.dash.badge_2110_title")) + '">' + esc(tr("plugin.switch_ports.dash.col_2110")) + "</span>"
                    : '<span class="muted">—</span>';
                return '<tr data-id="' + s.id + '"><td>' + vsm + "</td>" +
                    "<td>" + pill + "</td>" +
                    '<td><button type="button" class="dash-open">' + esc(s.name) + "</button></td>" +
                    '<td><span class="pill">' + esc(vlabel(s.transport)) + "</span></td>" +
                    "<td>" + (s.host ? esc(s.host) : '<span class="muted">—</span>') + "</td>" +
                    "<td>" + (s.site != null && s.site !== "" ? esc(s.site) : '<span class="muted">—</span>') + "</td>" +
                    "<td>" + p2110 + "</td>" +
                    "<td>" + place + "</td></tr>";
            }).join("");
            return rows || '<tr><td colspan="8" class="sw-empty">Aucun switch ne correspond aux filtres.</td></tr>';
        };
        // En-têtes cliquables (tri). data-label sert à régénérer « libellé + flèche » sans re-render.
        const arrow = (k) => dashSort === k ? (dashDir > 0 ? " ▲" : " ▼") : "";
        const th = (k, label, title) => '<th class="dash-sort" data-k="' + k + '" data-label="' + esc(label) + '"' +
            (title ? ' title="' + esc(title) + '"' : "") + ">" + esc(label) + arrow(k) + "</th>";
        const t2110 = (key) => esc(tr("plugin.switch_ports.dash." + key));
        host.innerHTML =
            '<div class="dash-head"><h2 style="margin:0">Parc de switchs <span class="muted">(' + switches.length + ")</span></h2>" +
            '<span class="dash-search-wrap"><input class="dash-search" id="dash-search" placeholder="Rechercher (nom, hôte, emplacement, site…)" value="' + esc(dashSearch) + '">' +
            '<button type="button" class="dash-search-clr" id="dash-search-clr" title="Effacer la recherche" aria-label="Effacer la recherche"' + (dashSearch ? "" : " hidden") + ">✕</button></span>" +
            '<select id="dash-vendor">' + venOpts + "</select>" +
            '<select id="dash-reach"><option value="">Tous statuts</option>' +
            '<option value="up"' + (dashReach === "up" ? " selected" : "") + ">Joignables</option>" +
            '<option value="down"' + (dashReach === "down" ? " selected" : "") + ">Injoignables</option></select>" +
            '<select id="dash-2110"><option value="">' + t2110("filter_2110_all") + "</option>" +
            '<option value="yes"' + (dash2110 === "yes" ? " selected" : "") + ">" + t2110("filter_2110_yes") + "</option>" +
            '<option value="no"' + (dash2110 === "no" ? " selected" : "") + ">" + t2110("filter_2110_no") + "</option></select>" +
            '<button class="btn dash-refresh" id="dash-refresh" aria-label="Rafraîchir les statuts" title="Rafraîchir les statuts">↻</button></div>' +
            (switches.length
                ? '<table class="sw-tbl dash-tbl"><thead><tr>' +
                  th("vsm", "N° VSM", "Numéro vu par le VSM (Ember+)") + th("status", "Statut") +
                  th("name", "Nom") + th("vendor", "Vendeur") + th("host", "Hôte") + th("site", "Site") +
                  th("p2110", tr("plugin.switch_ports.dash.col_2110"), tr("plugin.switch_ports.dash.badge_2110_title")) +
                  th("place", "Emplacement") +
                  "</tr></thead><tbody>" + rowsHtml() + "</tbody></table>"
                : '<div class="sw-empty">Aucun switch. Utilisez « + Ajouter un switch ».</div>');
        const tbody = host.querySelector(".dash-tbl tbody");
        const repaint = () => {
            if (!tbody) return;
            tbody.innerHTML = rowsHtml();
            tbody.querySelectorAll("tr[data-id]").forEach((row) => row.onclick = () => openSwitch(row.dataset.id));
        };
        const se = $("#dash-search"), clr = $("#dash-search-clr");
        if (se) se.oninput = () => { dashSearch = se.value; if (clr) clr.hidden = !dashSearch; repaint(); };
        if (clr) clr.onclick = () => { dashSearch = ""; if (se) se.value = ""; clr.hidden = true; repaint(); if (se) se.focus(); };
        const dv = $("#dash-vendor"); if (dv) dv.onchange = () => { dashVendor = dv.value; repaint(); };
        const dr = $("#dash-reach"); if (dr) dr.onchange = () => { dashReach = dr.value; repaint(); };
        const d2 = $("#dash-2110"); if (d2) d2.onchange = () => { dash2110 = d2.value; repaint(); };
        const rf = $("#dash-refresh"); if (rf) rf.onclick = async () => { rf.disabled = true; try { await CTX.api("status/refresh", { body: {} }); } catch (e) { } rf.disabled = false; renderDashboard(); };
        host.querySelectorAll(".dash-tbl .dash-sort").forEach((el) => el.onclick = () => {
            const k = el.dataset.k;
            if (dashSort === k) dashDir = -dashDir; else { dashSort = k; dashDir = 1; }
            host.querySelectorAll(".dash-tbl .dash-sort").forEach((h) =>      // MAJ flèches en place
                h.textContent = h.dataset.label + (dashSort === h.dataset.k ? (dashDir > 0 ? " ▲" : " ▼") : ""));
            repaint();
        });
        repaint();   // attache les onclick initiaux des lignes
    }

    function toggleInventoryButtons() {
        const has = !!curId;
        // En vue Parc, aucun switch n'est actif : on MASQUE le sélecteur et les actions
        // par-switch (Tester / Modifier / Supprimer n'ont pas de cible à cette étape).
        const dash = view === "dashboard";
        $("#sw-select").hidden = dash;
        ["sw-test", "sw-edit", "sw-del"].forEach((id) => {
            const b = $("#" + id); b.disabled = !has; b.hidden = dash;
        });
        majAdresse();
    }

    // L'adresse suit le switch ouvert. Elle n'était lisible qu'au Parc, alors qu'on en a besoin
    // sur TOUS les onglets — pour pinguer, ouvrir Winbox, ou simplement vérifier qu'on agit sur
    // l'équipement qu'on croit. Le port n'est affiché que s'il est forcé : le défaut dépend du
    // transport, et l'écrire ici laisserait croire à un réglage explicite.
    function majAdresse() {
        const h = $("#sw-host");
        if (!h) return;
        const s = cur();
        h.hidden = view === "dashboard" || !s || !s.host;
        if (h.hidden) return;
        const a = $("#sw-host-link");
        a.textContent = s.host + (s.port ? ":" + s.port : "");
        const u = urlWeb(s);
        if (u) a.href = u; else a.removeAttribute("href");
        a.title = u ? "Ouvrir l'interface web de « " + (s.name || "") + " » (" + vlabel(s.transport) +
                      ") dans un nouvel onglet — " + u
                    : "« " + (s.name || "") + " » est lu en " + (s.transport === "snmp" ? "SNMP" : "SSH") + " : pas d'interface web à ouvrir.";
    }

    // L'interface web de l'équipement vit à la MÊME base que son API : WebFig pour RouterOS, la
    // page SwOS, l'interface NX-OS. On reprend donc exactement les défauts des pilotes plutôt
    // qu'un choix propre à l'écran — deux vérités divergeraient, et le lien mènerait ailleurs
    // que là où l'outil parle. Le port n'est ajouté que s'il a été forcé : sinon il vaut déjà
    // celui du schéma, et l'écrire n'ajoute rien.
    function urlWeb(s) {
        // Le Catalyst se pilote en SSH : il n'y a pas d'interface web garantie derrière, et un
        // lien « ssh:// » ouvrirait au mieux un client que personne n'a configuré.
        if (s.transport === "ios_ssh" || s.scheme === "ssh" || s.transport === "snmp") return "";
        const sch = s.scheme || (s.transport === "swos" ? "http" : "https");
        return sch + "://" + s.host + (s.port ? ":" + s.port : "") + "/";
    }

    // Outils de la barre (ligne 2) ouvrant une vue : on matérialise l'outil courant par
    // un état actif sur son bouton, effacé dès qu'on revient au Parc ou à un switch.
    // Quel MENU s'allume pour quel écran. C'est le menu qu'on voit une fois le popup
    // refermé : mettre en avant l'entrée cachée n'apprendrait rien à personne.
    const TOOL_MENU = {
        "sw-templates": "sw-m-biblio", "sw-plans": "sw-m-biblio", "sw-models": "sw-m-biblio",
        "sw-drift": "sw-m-netbox", "sw-nbports": "sw-m-netbox",
        "sw-connected": "sw-m-diag", "sw-topo": "sw-m-diag", "sw-events": "sw-m-diag",
        "sw-slots": "sw-m-ctrl",
        "sw-recette": "sw-m-outillage",
        "sw-terrain": "sw-m-outillage", "sw-discover": "sw-m-outillage",
    };
    const MENU_BTNS = ["sw-m-biblio", "sw-m-netbox", "sw-m-diag", "sw-m-ctrl", "sw-m-outillage", "sw-m-inv"];
    function setActiveTool(id) {
        hideForm();      // toute navigation (Parc / switch / outil) ferme l'édition en cours
        closeMenus();
        const actif = TOOL_MENU[id];
        MENU_BTNS.forEach((b) => {
            const el = $("#" + b);
            if (el) el.classList.toggle("is-active", b === actif);
        });
    }

    // ── Ouverture / fermeture des menus ──
    // Un seul ouvert à la fois, refermé au clic ailleurs et à Échap : un menu qui reste
    // ouvert derrière l'écran qu'il vient d'appeler masque ce qu'on est venu voir.
    function closeMenus() {
        EL.querySelectorAll(".sw-menu-pop").forEach((p) => p.hidden = true);
        EL.querySelectorAll(".sw-menu-btn").forEach((b) => b.setAttribute("aria-expanded", "false"));
    }
    function wireMenus() {
        EL.querySelectorAll(".sw-menu").forEach((m) => {
            const btn = m.querySelector(".sw-menu-btn"), pop = m.querySelector(".sw-menu-pop");
            if (!btn || !pop) return;
            btn.onclick = (e) => {
                e.stopPropagation();
                const ouvert = !pop.hidden;
                closeMenus();
                pop.hidden = ouvert;
                btn.setAttribute("aria-expanded", String(!ouvert));
            };
            pop.onclick = (e) => e.stopPropagation();
        });
        document.addEventListener("click", closeMenus);
        document.addEventListener("keydown", (e) => { if (e.key === "Escape") closeMenus(); });
    }

    function showForm(mode) {
        formMode = mode;
        const f = $("#sw-form"); f.hidden = false;
        const s = mode === "edit" ? cur() : null;
        $("#f-name").value = s ? s.name : "";
        $("#f-transport").value = s ? s.transport : "nxapi";
        $("#f-host").value = s ? (s.host || "") : "";
        $("#f-swp08").value = s ? (s.swp08_code || "") : "";
        // En AJOUT, le champ suivra le nom ; en ÉDITION, le code existant est celui qui est
        // publié au contrôleur — le remplacer d'office déplacerait le câblage.
        codeTouche = (mode === "edit");
        $("#f-scheme").value = s ? (s.scheme || defaultScheme(s.transport))
                                 : defaultScheme($("#f-transport").value);
        $("#f-port").value = s && s.port ? s.port : "";
        schemeTouched = false;      // repart neuf à chaque ouverture du formulaire
        $("#f-user").value = s ? (s.username || "") : "";
        $("#f-pass").value = "";
        if ($("#f-secret")) {
            $("#f-secret").value = "";
            $("#f-secret").placeholder = s && s.has_secret ? "inchangé si laissé vide" : "vide = mot de passe du compte";
        }
        // Le mot de passe ne se relit jamais : en ÉDITION, laisser vide conserve l'existant ;
        // en AJOUT, laisser vide ne conserve rien. Deux situations opposées, donc deux textes —
        // « inchangé si vide » sur une création laissait croire qu'un mot de passe existait.
        $("#f-pass").placeholder = s ? "inchangé si laissé vide" : "à saisir";
        $("#f-verify").checked = s ? !!s.verify_tls : false;
        $("#f-2110").checked = s ? !!s.is_2110 : false;
        if ($("#f-snmpwrite")) $("#f-snmpwrite").checked = s ? !!s.snmp_write : false;
        $("#f-site").value = s && s.site != null ? s.site : "";
        fillSlotSelect(s ? s.vsm_index : null);
        fillNetboxSiteSelect(s ? (s.netbox_site || "") : "");
        $("#f-location").value = s ? (s.location || "") : "";
        $("#f-room").value = s ? (s.room || "") : "";
        $("#f-rack").value = s ? (s.rack || "") : "";
        $("#f-unit").value = s ? (s.unit || "") : "";
        $("#f-desc").value = s ? (s.description || "") : "";
        // Déplie le bloc optionnel si l'on édite un switch qui a déjà des infos d'inventaire.
        setOptional(!!(s && (s.netbox_site || s.location || s.room || s.rack || s.unit || s.description)));
        // « Enregistrer + nouveau » n'a de sens qu'à l'ajout, pas en édition.
        $("#f-save-new").style.display = (mode === "edit") ? "none" : "";
        syncTransportFields();
        $("#f-port").placeholder = String(PORT_BY_SCHEME[$("#f-scheme").value] || 443) + " par défaut";
    }
    function hideForm() { $("#sw-form").hidden = true; formMode = null; }

    // Slots VSM : bloc de 100 par switch (slot n → ports VSM n01–n99). Le select ne propose que
    // les slots LIBRES (non pris par un AUTRE switch) + le slot courant + « non assigné ».
    function slotRange() {
        return Math.max(switches.length, ...switches.map((s) => s.vsm_index || 0), 1);
    }
    function fillSlotSelect(current) {
        const sel = $("#f-slot"); if (!sel) return;
        const taken = new Set(switches.map((s) => s.vsm_index).filter((v) => v != null));
        let html = '<option value="">— (non assigné)</option>';
        for (let i = 1; i <= slotRange(); i++) {
            if (taken.has(i) && i !== current) continue;          // pris par un autre switch
            const lo = i * 100 + 1, hi = i * 100 + 99;
            html += '<option value="' + i + '"' + (i === current ? " selected" : "") +
                    ">Slot " + i + " (VSM " + lo + "–" + hi + ")</option>";
        }
        sel.innerHTML = html;
    }

    // Bloc inventaire optionnel : repliable (divulgation progressive).
    function setOptional(open) {
        const o = $("#f-optional"), b = $("#f-opt-toggle");
        if (!o || !b) return;
        o.hidden = !open;
        b.setAttribute("aria-expanded", open ? "true" : "false");
        b.textContent = (open ? "▾ " : "▸ ") + "Inventaire (optionnel)";
    }
    function toggleOptional() { setOptional($("#f-optional").hidden); }

    // Raccourcis clavier (efficacité power-user) : « / » focus le sélecteur, « r » rafraîchit,
    // ←/→ changent d'onglet. Inactifs pendant la saisie ou si une modale est ouverte.
    function onShortcut(e) {
        if (e.ctrlKey || e.metaKey || e.altKey) return;
        const t = e.target, tag = t && t.tagName;
        if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT" || (t && t.isContentEditable)) return;
        if ($(".sw-modal")) return;
        if (e.key === "/") { const s = $("#sw-select"); if (s) { e.preventDefault(); s.focus(); } }
        else if (e.key === "r" || e.key === "R") { if (view === "dashboard") renderDashboard(); else if (curId) loadCurrent({ fresh: true }); }
        else if ((e.key === "ArrowLeft" || e.key === "ArrowRight") && view === "switch" && !$("#sw-tabs").hidden) {
            const ids = [...$("#sw-tabs").querySelectorAll(".tab")].map((b) => b.dataset.tab);
            const i = ids.indexOf(tab);
            if (ids.length > 1 && i >= 0) { tab = ids[(i + (e.key === "ArrowRight" ? 1 : ids.length - 1)) % ids.length]; renderTabs(); renderTab(); startPolling(); }
        }
    }

    function syncTransportFields() {
        const t = $("#f-transport").value;
        // Champs de connexion (hôte/identifiants) : tout sauf le simulateur.
        EL.querySelectorAll(".f-conn").forEach((e) => e.style.display = t === "sim" ? "none" : "");
        // Indice « feature nxapi » : seulement Cisco NX-OS.
        EL.querySelectorAll(".f-nx").forEach((e) => e.style.display = t === "nxapi" ? "" : "none");
        // Enable secret et indice SSH : seulement le Catalyst. Le TLS n'a pas de sens en SSH.
        // Second secret : enable secret du Catalyst, ou clé de chiffrement SNMPv3.
        const enCli = t === "ios_ssh" || t === "netgear_ssh";
        EL.querySelectorAll(".f-ios").forEach((e) => e.style.display = (enCli || t === "snmp") ? "" : "none");
        EL.querySelectorAll(".f-ng").forEach((e) => e.style.display = t === "netgear_ssh" ? "" : "none");
        EL.querySelectorAll(".f-snmp").forEach((e) => e.style.display = t === "snmp" ? "" : "none");
        EL.querySelectorAll("span.sw-hint.f-ios").forEach((e) => e.style.display = t === "ios_ssh" ? "" : "none");
        const v = $("#f-verify"); if (v) v.closest("label").style.display = (enCli || t === "snmp") ? "none" : "";
        // Les mêmes champs changent de SENS en SNMP : les nommer d'après ce qu'on y tape.
        const lib = (id, txt) => { const l = EL.querySelector('label[for="' + id + '"]'); if (l) l.innerHTML = txt; };
        if (t === "snmp") {
            lib("f-user", 'Utilisateur v3 <span class="muted">(vide = v2c)</span>');
            lib("f-pass", 'Communauté v2c <span class="muted">· ou mot de passe SHA en v3</span>');
            lib("f-secret", 'Mot de passe AES <span class="muted">(v3, facultatif)</span>');
        } else {
            lib("f-user", "Identifiant");
            lib("f-pass", "Mot de passe");
            lib("f-secret", 'Enable secret <span class="muted">(si différent du mot de passe)</span>');
        }
    }

    // ── Schéma et port : une paire, un défaut par transport (miroir du serveur) ──
    // SwOS n'écoute qu'en HTTP ; NX-API et RouterOS REST en HTTPS. Proposer https à tout le
    // monde revenait à pré-remplir une combinaison impossible pour SwOS.
    const SCHEME_BY_TRANSPORT = { swos: "http", nxapi: "https", ros_rest: "https", sim: "http", ios_ssh: "ssh", netgear_ssh: "ssh", snmp: "snmp" };
    const PORT_BY_SCHEME = { http: 80, https: 443, ssh: 22, snmp: 161 };
    let schemeTouched = false;      // l'opérateur a choisi le schéma lui-même → on n'y touche plus

    function defaultScheme(t) { return SCHEME_BY_TRANSPORT[t] || "https"; }

    function syncSchemePort() {
        const sc = $("#f-scheme").value, dflt = PORT_BY_SCHEME[sc] || 443;
        $("#f-port").placeholder = String(dflt) + " par défaut";
        // Port RÉSIDUEL : celui laissé par le schéma précédent (443 en http, 80 en https). Le
        // laisser produisait un « http://switch:443 » aussi muet que le https qu'on corrigeait.
        // Un port réellement choisi (8080, 8291…) n'est pas touché.
        const p = parseInt($("#f-port").value, 10);
        if (p === 80 || p === 443 || p === 22 || p === 161) { if (p !== dflt) $("#f-port").value = ""; }
    }

    function onTransportChange() {
        if (!schemeTouched) $("#f-scheme").value = defaultScheme($("#f-transport").value);
        syncSchemePort();
        syncTransportFields();
    }

    // Proposition de code SW-P-08, en MIROIR du serveur (`_swp08_auto_code`) : initiales des
    // mots, puis tous les chiffres du nom. Elle s'affiche pendant la frappe pour qu'on puisse
    // l'ajuster — sinon on ne découvre le code déduit qu'APRÈS l'enregistrement, et il est déjà
    // figé dans la fiche.
    function codeAuto(nom, pris) {
        const base = (nom || "").normalize("NFKD").replace(/[\u0300-\u036f]/g, "");
        const mots = base.split(/[^A-Za-z0-9]+/).filter(Boolean);
        const lettres = mots.filter((m) => /^[A-Za-z]/.test(m)).map((m) => m[0]).join("").toUpperCase();
        const chiffres = (base.match(/\d/g) || []).join("");
        let propose = (lettres + chiffres).slice(0, 5) || "SW";
        const deja = new Set((pris || []).map((x) => String(x).toUpperCase()));
        if (!deja.has(propose.toUpperCase())) return propose;
        for (let n = 2; n < 100; n++) {
            const cand = propose.slice(0, 5 - String(n).length) + n;
            if (!deja.has(cand.toUpperCase())) return cand;
        }
        return propose;
    }

    // Le champ suit le nom TANT QU'ON N'Y A PAS TOUCHÉ. Dès que l'opérateur le corrige, il est
    // à lui : on cesse de l'écraser, y compris s'il renomme le switch ensuite.
    let codeTouche = false;
    function majCodePropose() {
        const champ = $("#f-swp08");
        if (!champ || codeTouche) return;
        const pris = (switches || []).filter((x) => x.id !== curId || formMode !== "edit")
                                     .map((x) => x.swp08_code).filter(Boolean);
        champ.value = codeAuto($("#f-name").value, pris);
    }

    function formBody() {
        const body = {
            name: $("#f-name").value.trim(),
            transport: $("#f-transport").value,
            site: $("#f-site").value !== "" ? parseInt($("#f-site").value) : null,
            slot: $("#f-slot") && $("#f-slot").value !== "" ? parseInt($("#f-slot").value) : null,
            host: $("#f-host").value.trim(),
            swp08_code: $("#f-swp08").value.trim().toUpperCase(),
            scheme: $("#f-scheme").value,
            port: $("#f-port").value ? parseInt($("#f-port").value) : null,
            username: $("#f-user").value.trim(),
            verify_tls: $("#f-verify").checked,
            is_2110: $("#f-2110").checked,
            snmp_write: $("#f-snmpwrite") ? $("#f-snmpwrite").checked : false,
            location: $("#f-location").value.trim(),
            room: $("#f-room").value.trim(),
            rack: $("#f-rack").value.trim(),
            unit: $("#f-unit").value.trim(),
            description: $("#f-desc").value.trim(),
            netbox_site: $("#f-netbox-site") ? $("#f-netbox-site").value : "",
        };
        if ($("#f-pass").value) body.password = $("#f-pass").value;   // ne change que si saisi
        if ($("#f-secret") && $("#f-secret").value) body.secret = $("#f-secret").value;
        return body;
    }

    // Liste des sites NetBox (cache) pour le sélecteur de rapprochement.
    let netboxSites = null;
    async function fillNetboxSiteSelect(selected) {
        const sel = $("#f-netbox-site");
        if (!sel) return;
        if (!netboxSites) {
            try { netboxSites = (await CTX.api("netbox/sites")).sites || []; }
            catch (e) { netboxSites = []; }
        }
        sel.innerHTML = '<option value="">— (non rapproché)</option>' +
            netboxSites.map((s) => '<option value="' + esc(s.slug) + '">' + esc(s.name) +
                (s.number != null ? " (n° " + s.number + ")" : "") + "</option>").join("");
        sel.value = selected || "";
    }

    // ── Drift NetBox ↔ switch (lecture seule) ──
    async function showDrift() {
        const s = cur();
        if (!s) { CTX.toast("Sélectionnez d'abord un switch.", "warning"); return; }
        stopPolling(); selPort = null; $("#sw-tabs").hidden = true;
        const c = $("#sw-content");
        c.innerHTML = '<div class="meta">Comparaison à NetBox…</div>';
        let d;
        try { d = await CTX.api("switches/" + s.id + "/drift"); }
        catch (e) { c.innerHTML = '<div class="mdl-head"><button class="btn drift-back" type="button">← Retour</button></div><div class="sw-empty" style="color:var(--status-stopped-fg)">' + esc(e.message) + "</div>"; c.querySelector(".drift-back").onclick = renderCurrentView; return; }
        const ETAT = { ok: ["ok", "up"], nom_diverge: ["nom diffère", "warn"],
                       manquant_sur_switch: ["absent du switch", "down"], absent_de_netbox: ["hors NetBox", "unk"] };
        // États actionnables → clé d'action _l2_diff. Suppression (hors NetBox) = opt-in (décochée).
        const KEY = { manquant_sur_switch: "vlan-add-", nom_diverge: "vlan-set-", absent_de_netbox: "vlan-remove-" };
        const DEFON = { manquant_sur_switch: true, nom_diverge: true, absent_de_netbox: false };
        const canApply = capsList.includes("vlan") && capsList.includes("snapshot");
        // Le rôle vient de NetBox ; à défaut on montre la base du préfixe telle quelle, sans
        // traduire un octet en nom de plan — le code ne connaît pas le plan de l'installation.
        const planLabel = (r) => r.role ? esc(r.role) : (r.base ? esc(r.base) + ".x" : "—");
        const rows = (d.rows || []).map((r) => {
            const e = ETAT[r.etat] || [r.etat, "unk"];
            const chk = (canApply && KEY[r.etat]) ? '<input type="checkbox" class="drift-appr" value="' + KEY[r.etat] + r.vid + '"' + (DEFON[r.etat] ? " checked" : "") + ">" : "";
            return "<tr><td>" + chk + "</td><td>" + r.vid + "</td><td>" + esc(r.name_netbox || "—") + "</td><td>" + esc(r.name_switch || "—") +
                "</td><td>" + planLabel(r) + '</td><td><span class="dash-pill ' + e[1] + '">' + e[0] + "</span></td></tr>";
        }).join("");
        const nAct = (d.rows || []).filter((r) => KEY[r.etat]).length;
        const sm = d.summary || {}, st = d.site || {};
        c.innerHTML =
            '<div class="mdl-head"><button class="btn drift-back" type="button">← Retour</button>' +
            '<h3 style="margin:0">Drift NetBox — ' + esc(s.name) + "</h3></div>" +
            '<div class="nbx-banner">Site NetBox : <b>' + esc(st.name || "?") + "</b>" +
            (st.number != null ? " (n° " + st.number + ")" : "") + " · " +
            (sm.ok || 0) + " ok · " + (sm.nom_diverge || 0) + " nom≠ · " +
            (sm.manquant_sur_switch || 0) + " absents du switch · " + (sm.absent_de_netbox || 0) + " hors NetBox</div>" +
            ((canApply && nAct) ?
                '<div class="sw-actions"><button class="btn btn-orange drift-apply" type="button">↩ Appliquer au switch…</button>' +
                '<button class="btn drift-toggle" type="button">Tout (dé)cocher</button>' +
                '<span class="sw-hint">crée les VLAN manquants / corrige les noms ; un point de restauration est créé avant.</span></div>' : "") +
            (d.list_vlans_error ? '<div class="sw-msg-error">Lecture VLAN du switch impossible : ' + esc(d.list_vlans_error) + "</div>" : "") +
            (rows ? '<table class="sw-tbl"><thead><tr><th></th><th>VID</th><th>Nom NetBox</th><th>Nom switch</th><th>Plan</th><th>État</th></tr></thead><tbody>' + rows + "</tbody></table>"
                  : '<div class="sw-empty">Aucun VLAN à comparer.</div>');
        c.querySelector(".drift-back").onclick = renderCurrentView;
        const ab = c.querySelector(".drift-apply"); if (ab) ab.onclick = () => applyDrift(s.id);
        const tg = c.querySelector(".drift-toggle");
        if (tg) tg.onclick = () => {
            const boxes = c.querySelectorAll(".drift-appr"), all = Array.from(boxes).every((b) => b.checked);
            boxes.forEach((b) => (b.checked = !all));
        };
    }
    async function applyDrift(sid) {
        const c = $("#sw-content");
        const keys = Array.from(c.querySelectorAll(".drift-appr:checked")).map((x) => x.value);
        if (!keys.length) { CTX.toast("Aucun écart coché.", "error"); return; }
        if (!confirm("Appliquer " + keys.length + " changement(s) VLAN au switch depuis NetBox ?\nUn point de restauration sera créé avant (rollback sans reboot).")) return;
        c.querySelectorAll(".drift-apply").forEach((b) => { b.disabled = true; b.textContent = "Application…"; });
        try {
            const r = await CTX.api("switches/" + sid + "/netbox/apply", { body: { keys } });
            CTX.toast(r.applied + " changement(s) appliqué(s)" + (r.failed ? " · " + r.failed + " échec(s)" : "") +
                (r.snapshot ? " · point de restauration créé" : "") + ".", r.failed ? "error" : "info");
            showDrift();
        } catch (e) { CTX.toast(e.message, "error"); showDrift(); }
    }

    // ── Ports ↔ NetBox (lecture seule) : VLAN switch vs NetBox + voisin câblé (machine/port) ──
    async function showNetboxPorts() {
        const s = cur();
        if (!s) { CTX.toast("Sélectionnez d'abord un switch.", "warning"); return; }
        stopPolling(); selPort = null; $("#sw-tabs").hidden = true;
        const c = $("#sw-content");
        c.innerHTML = '<div class="meta">Lecture NetBox…</div>';
        let d;
        try { d = await CTX.api("switches/" + s.id + "/netbox/ports"); }
        catch (e) { c.innerHTML = '<div class="mdl-head"><button class="btn nbp-back" type="button">← Retour</button></div><div class="sw-msg-error">' + esc(e.message) + "</div>"; c.querySelector(".nbp-back").onclick = renderCurrentView; return; }
        const nbVlan = (nb) => {
            if (!nb || !nb.mode) return '<span class="muted">—</span>';
            if (nb.mode === "access") return "access " + (nb.untagged != null ? nb.untagged : "?");
            if (nb.mode === "tagged") return "trunk " + (nb.tagged || []).join(",") + (nb.untagged != null ? " (nat " + nb.untagged + ")" : "");
            if (nb.mode === "tagged-all") return "trunk (tous)";
            return '<span class="muted">—</span>';
        };
        const nbNeigh = (nb) => (nb && nb.neighbor && nb.neighbor.device)
            ? esc(nb.neighbor.device) + ' <span class="muted">/ ' + esc(nb.neighbor.port || "?") + "</span>"
            : '<span class="muted">—</span>';
        const rows = (d.rows || []).map((r) => {
            const st = !r.enabled ? "unk" : (r.link === "up" ? "up" : "down");
            const stl = !r.enabled ? "off" : (r.link === "up" ? "up" : "down");
            return "<tr><td>" + esc(r.port) + (r.trunk ? ' <span class="sw-trunk-tag">TRUNK</span>' : "") + "</td>" +
                '<td><span class="dash-pill ' + st + '">' + stl + "</span>" + (r.speed ? " " + esc(gbps(r.speed)) : "") + "</td>" +
                "<td>" + (r.vlan_switch == null ? '<span class="muted">?</span>' : esc(String(r.vlan_switch))) + "</td>" +
                "<td>" + nbVlan(r.netbox) + "</td><td>" + nbNeigh(r.netbox) + "</td>" +
                '<td class="muted">' + esc(r.desc_switch || "—") + "</td></tr>";
        }).join("");
        const dev = d.device || {}, un = d.unmatched_netbox || [];
        c.innerHTML =
            '<div class="mdl-head"><button class="btn nbp-back" type="button">← Retour</button>' +
            '<h3 style="margin:0">Ports ↔ NetBox — ' + esc(s.name) + "</h3></div>" +
            '<div class="nbx-banner">Device NetBox : <b>' + esc(dev.name || "?") + "</b>" +
            " · jointure par nom d'interface. <b>Lecture seule.</b>" +
            (un.length ? " · " + un.length + " interface(s) NetBox sans port switch correspondant (" + esc(un.slice(0, 6).join(", ")) + (un.length > 6 ? "…" : "") + ")" : "") + "</div>" +
            (d.list_error ? '<div class="sw-msg-error">Lecture des ports du switch impossible : ' + esc(d.list_error) + "</div>" : "") +
            (rows ? '<table class="sw-tbl"><thead><tr><th>Port</th><th>État</th><th>VLAN switch</th><th>VLAN NetBox</th><th>Voisin (NetBox)</th><th>Desc switch</th></tr></thead><tbody>' + rows + "</tbody></table>"
                  : '<div class="sw-empty">Aucun port à afficher.</div>');
        c.querySelector(".nbp-back").onclick = renderCurrentView;
    }

    // ── « Qui est branché là » : @MAC apprises (FDB) + voisins LLDP par port (lecture seule) ──
    async function showConnected() {
        const s = cur();
        if (!s) { CTX.toast("Sélectionnez d'abord un switch.", "warning"); return; }
        if (!capsList.includes("fdb")) { CTX.toast("Table d'@MAC non disponible pour ce switch.", "warning"); return; }
        stopPolling(); selPort = null; $("#sw-tabs").hidden = true;
        const c = $("#sw-content");
        c.innerHTML = '<div class="meta">Lecture des @MAC / voisins…</div>';
        let d;
        try { d = await CTX.api("switches/" + s.id + "/connected"); }
        catch (e) { c.innerHTML = '<div class="mdl-head"><button class="btn cnx-back" type="button">← Retour</button></div><div class="sw-msg-error">' + esc(e.message) + "</div>"; c.querySelector(".cnx-back").onclick = renderCurrentView; return; }
        const neighCell = (n) => (n && (n.name || n.remote_port))
            ? esc(n.name || "?") + (n.remote_port ? ' <span class="muted">/ ' + esc(n.remote_port) + "</span>" : "") + (n.ip ? ' <span class="muted">· ' + esc(n.ip) + "</span>" : "")
            : '<span class="muted">—</span>';
        const macCell = (macs) => {
            if (!macs || !macs.length) return '<span class="muted">—</span>';
            const list = macs.map((m) => '<code>' + esc(m.mac) + "</code>" + (m.vlan != null ? ' <span class="muted">v' + esc(String(m.vlan)) + "</span>" : "")).join("<br>");
            return (macs.length > 1 ? '<b>' + macs.length + "</b> · " : "") + list;
        };
        const rows = (d.rows || []).map((r) => {
            const st = !r.enabled ? "unk" : (r.link === "up" ? "up" : "down");
            const stl = !r.enabled ? "off" : (r.link === "up" ? "up" : "down");
            return "<tr><td>" + esc(r.port) + "</td>" +
                '<td><span class="dash-pill ' + st + '">' + stl + "</span>" + (r.speed ? " " + esc(gbps(r.speed)) : "") + "</td>" +
                "<td>" + neighCell(r.neighbor) + "</td><td>" + macCell(r.macs) + "</td></tr>";
        }).join("");
        const extra = (d.extra || []).map((r) =>
            '<tr><td colspan="2" class="muted">' + esc(r.port || "?") + " <span class=\"muted\">(hors liste)</span></td>" +
            "<td>" + neighCell(r.neighbor) + "</td><td>" + macCell(r.macs) + "</td></tr>"
        ).join("");
        c.innerHTML =
            '<div class="mdl-head"><button class="btn cnx-back" type="button">← Retour</button>' +
            '<h3 style="margin:0">Connecté — ' + esc(s.name) + "</h3></div>" +
            '<div class="nbx-banner">' + (d.fdb_count || 0) + " @MAC apprises · " + (d.neighbor_count || 0) +
            " voisin(s) LLDP. <b>Lecture seule.</b> @MAC dynamiques = ce qui a émis du trafic récemment.</div>" +
            (d.fdb_error ? '<div class="sw-msg-error">Table d\'@MAC : ' + esc(d.fdb_error) + "</div>" : "") +
            (d.list_error ? '<div class="sw-msg-error">Lecture des ports : ' + esc(d.list_error) + "</div>" : "") +
            ((rows || extra) ? '<table class="sw-tbl"><thead><tr><th>Port</th><th>État</th><th>Voisin LLDP</th><th>@MAC (VLAN)</th></tr></thead><tbody>' + rows + extra + "</tbody></table>"
                  : '<div class="sw-empty">Aucune @MAC ni voisin (table vide).</div>');
        c.querySelector(".cnx-back").onclick = renderCurrentView;
    }

    // ── Slots VSM (vue globale) : affecter chaque slot pilotable (bloc de 100) à un switch ──
    async function showSlots() {
        view = "slots"; stopPolling(); $("#sw-tabs").hidden = true;
        const c = $("#sw-content");
        try { switches = await CTX.api("switches"); } catch (e) { CTX.toast(e.message, "error"); }
        const byslot = {};
        switches.forEach((s) => { if (s.vsm_index != null) byslot[s.vsm_index] = s; });
        const count = slotRange() + slotsExtra;
        let rows = "";
        for (let i = 1; i <= count; i++) {
            const occ = byslot[i];
            const opts = '<option value="">— libre —</option>' + switches.map((s) =>
                '<option value="' + s.id + '"' + (occ && occ.id === s.id ? " selected" : "") + ">" +
                esc(s.name) + (s.host ? " (" + esc(s.host) + ")" : "") + "</option>").join("");
            rows += '<tr><td><b>Slot ' + i + '</b> <span class="muted">· VSM ' + (i * 100 + 1) +
                    "–" + (i * 100 + 99) + '</span></td>' +
                    '<td><select class="slot-pick" data-slot="' + i + '">' + opts + "</select></td></tr>";
        }
        const unassigned = switches.filter((s) => s.vsm_index == null);
        c.innerHTML =
            '<div class="mdl-head"><button class="btn slots-home" type="button">← Parc</button>' +
            '<h3 style="margin:0">Slots VSM</h3></div>' +
            '<div class="nbx-banner">Chaque slot = un bloc de ports pilotable par le VSM (slot <b>n</b> → ' +
            "ports VSM <b>n01–n99</b>). Un switch sans slot n'est <b>pas</b> exposé au VSM." +
            (unassigned.length ? ' <b>' + unassigned.length + "</b> switch(s) non assigné(s)." : "") + "</div>" +
            '<table class="sw-tbl"><thead><tr><th>Slot</th><th>Switch</th></tr></thead><tbody>' + rows + "</tbody></table>" +
            '<div class="sw-actions"><button class="btn slots-more" type="button" title="Afficher un slot de plus">+ Slot</button></div>';
        c.querySelector(".slots-home").onclick = () => showDashboard();
        c.querySelector(".slots-more").onclick = () => { slotsExtra++; showSlots(); };
        c.querySelectorAll(".slot-pick").forEach((sel) => {
            sel.onchange = async () => {
                const slot = parseInt(sel.dataset.slot), switch_id = sel.value || null;
                try {
                    await CTX.api("slots", { body: { slot, switch_id } });
                    CTX.toast("Slot " + slot + (switch_id ? " assigné" : " libéré") + ".", "info");
                } catch (e) { CTX.toast(e.message, "error"); }
                showSlots();
            };
        });
    }

    // Modale « Surveiller » : crée un moniteur (métrique + seuil) sur un port. Réutilise .sw-modal.
    async function monitorModal(port) {
        let avail = [];
        try { avail = (await CTX.api("switches/" + curId + "/monitors")).available_metrics || []; }
        catch (e) { CTX.toast(e.message, "error"); return; }
        if (!avail.length) { CTX.toast("Aucune métrique surveillable sur ce switch.", "warning"); return; }
        const ov = document.createElement("div");
        ov.className = "sw-modal";
        ov.innerHTML = '<div class="sw-modal-box sw-modal-sm" role="dialog" aria-modal="true" aria-label="Surveiller un port">' +
            '<div class="sw-modal-head"><strong>🔔 Surveiller — ' + esc(port) + '</strong><button class="btn btn-sm sw-modal-x" type="button" aria-label="Fermer">✕</button></div>' +
            '<label class="sw-prompt-lbl" for="mon-metric">Métrique</label>' +
            '<select class="sw-prompt-in" id="mon-metric">' + avail.map((m, i) => '<option value="' + i + '">' + esc(m.label) + "</option>").join("") + "</select>" +
            '<label class="sw-prompt-lbl" for="mon-thr" style="margin-top:8px">Seuil d\'alerte</label>' +
            '<div class="sw-inline"><span class="mon-op muted"></span><input class="sw-prompt-in" id="mon-thr" type="number" step="any" style="flex:1">' +
            '<span class="mon-unit muted"></span></div>' +
            '<div class="sw-modal-actions"><button class="btn btn-green mon-ok" type="button">Activer la surveillance</button>' +
            '<button class="btn mon-cancel" type="button">Annuler</button></div></div>';
        EL.appendChild(ov);
        const sel = ov.querySelector("#mon-metric"), thr = ov.querySelector("#mon-thr");
        const sync = () => { const m = avail[sel.value | 0]; ov.querySelector(".mon-op").textContent = (m.op === "<" ? "<" : ">") + " "; ov.querySelector(".mon-unit").textContent = m.unit || ""; thr.value = m.default; };
        sel.onchange = sync; sync();
        const close = () => { document.removeEventListener("keydown", onKey); ov.remove(); };
        const onKey = (e) => { if (e.key === "Escape") close(); };
        document.addEventListener("keydown", onKey);
        ov.querySelector(".sw-modal-x").onclick = close;
        ov.querySelector(".mon-cancel").onclick = close;
        ov.onclick = (e) => { if (e.target === ov) close(); };
        ov.querySelector(".mon-ok").onclick = async () => {
            const m = avail[sel.value | 0];
            try {
                await CTX.api("switches/" + curId + "/monitors", { body: { port, metric: m.metric, threshold: thr.value } });
                CTX.toast("Surveillance activée sur " + port + " (" + m.label + ").", "info");
                close();
            } catch (e) { CTX.toast(e.message, "error"); }
        };
        sel.focus();
    }

    // ── Supervision (parc) : moniteurs opt-in (niveau 2) + journal d'événements (niveau 1) ──
    const monThresholdLabel = (m) => {
        const op = m.op === "<" ? "<" : ">";
        const t = (m.metric === "throughput") ? (m.threshold / 1e9).toFixed(2) + " G"
                : m.threshold + (m.unit ? " " + m.unit : "");
        return op + " " + t;
    };
    function sparkSvg(hist) {
        if (!hist || hist.length < 2) return "";
        const w = 80, h = 18, lo = Math.min(...hist), hi = Math.max(...hist), span = (hi - lo) || 1;
        const pts = hist.map((v, i) => (i / (hist.length - 1) * w).toFixed(1) + "," + (h - (v - lo) / span * h).toFixed(1)).join(" ");
        return '<svg class="sw-spark" width="' + w + '" height="' + h + '" viewBox="0 0 ' + w + " " + h + '" preserveAspectRatio="none"><polyline points="' + pts + '" fill="none" stroke="currentColor" stroke-width="1.5"/></svg>';
    }
    async function showSupervision() {
        stopPolling(); selPort = null; $("#sw-tabs").hidden = true;
        const c = $("#sw-content");
        c.innerHTML = '<div class="meta">Chargement de la supervision…</div>';
        let mons = [], evs = [], alertCfg = { enabled: false, to: "", wired: false };
        try { mons = (await CTX.api("monitors")).monitors || []; } catch (e) { /* */ }
        try { evs = (await CTX.api("events")).events || []; } catch (e) { /* */ }
        try { alertCfg = await CTX.api("alerts"); } catch (e) { /* */ }
        const SEV_LABEL = { error: "Erreur", warn: "Avertissement", info: "Info" };
        const SEV_PILL  = { error: "down", warn: "warn", info: "accent" };
        const KIND = { switch_down: "Switch injoignable", switch_up: "Switch joignable",
                       monitor_breach: "Seuil franchi", monitor_clear: "Rentré dans les seuils" };
        // Colonnes du journal (ordre canonique) : clé, libellé, triable, rendu de cellule.
        // Le sélecteur (afficher/masquer) est persisté en localStorage ; ≥ 1 colonne garantie.
        const evCols = [
            { k: "ts",       label: "Quand",     sort: true,  cell: (e) => '<td class="muted">' + esc((e.ts || "").replace("T", " ")) + "</td>" },
            { k: "severity", label: "Sévérité",  sort: true,  cell: (e) => '<td><span class="dash-pill ' + (SEV_PILL[e.severity] || "unk") + '">' + esc(SEV_LABEL[e.severity] || e.severity || "—") + "</span></td>" },
            { k: "switch",   label: "Switch",    sort: true,  cell: (e) => "<td>" + esc(e.switch || "?") + (e.port ? ' <span class="muted">/ ' + esc(e.port) + "</span>" : "") + "</td>" },
            { k: "kind",     label: "Événement", sort: true,  cell: (e) => "<td>" + esc(KIND[e.kind] || e.kind || "") + "</td>" },
            { k: "detail",   label: "Détail",    sort: false, cell: (e) => '<td class="muted">' + esc(e.detail || "") + "</td>" },
        ];
        // Colonnes des « Moniteurs actifs ». La colonne d'actions (Activer/Suppr.) reste
        // Âge d'un relevé, en clair : « il y a 4 min ». On ne rend jamais un horodatage brut
        // dans une colonne de supervision — ce qu'on veut savoir, c'est la fraîcheur.
        const monAge = (ts) => {
            if (!ts) return "";
            const s = Math.max(0, Math.round(Date.now() / 1000 - ts));
            if (s < 120) return "il y a " + s + " s";
            if (s < 7200) return "il y a " + Math.round(s / 60) + " min";
            return "il y a " + Math.round(s / 3600) + " h";
        };
        // TOUJOURS affichée, hors sélecteur. Même grammaire que le journal.
        const monCols = [
            { k: "swport",    label: "Switch / Port", cell: (m) => "<td>" + esc(m.switch_name || "?") + ' <span class="muted">/ ' + esc(m.port) + "</span></td>" },
            { k: "metric",    label: "Métrique",      cell: (m) => "<td>" + esc(m.label || m.metric) + "</td>" },
            // Une valeur PÉRIMÉE reste affichée — elle renseigne encore — mais grisée et
            // datée : sans cela, la dernière mesure réussie passait pour la mesure courante,
            // indéfiniment. Un chiffre sans âge est une affirmation ; avec son âge, c'est un
            // relevé.
            { k: "value",     label: "Valeur",        cell: (m) => {
                if (!m.value) return '<td><span class="muted">—</span> ' + sparkSvg(m.hist) + "</td>";
                if (!m.stale) return '<td>' + esc(m.value) + " " + sparkSvg(m.hist) + "</td>";
                return '<td class="muted" title="Aucune mesure ne revient : valeur du dernier relevé réussi">'
                    + esc(m.value) + ' <span class="mon-stale">' + esc(monAge(m.ts)) + "</span> "
                    + sparkSvg(m.hist) + "</td>";
            } },
            { k: "threshold", label: "Seuil",         cell: (m) => '<td class="muted">' + esc(monThresholdLabel(m)) + "</td>" },
            { k: "state",     label: "État",          cell: (m) => {
                // « Pas de mesure » n'est pas « conforme » : la pastille le dit au lieu de
                // rester au vert sur un verdict que plus rien n'alimente.
                if (m.stale) return '<td><span class="dash-pill unk" title="Mesure interrompue">sans mesure</span></td>';
                const s = m.breach === true ? ["Alerte", "down"] : (m.breach === false ? ["OK", "up"] : ["…", "unk"]);
                return '<td><span class="dash-pill ' + s[1] + '">' + s[0] + "</span></td>"; } },
        ];
        const monActions = (m) => '<td><input type="checkbox" class="ios-toggle mon-on" title="Activer / désactiver" data-id="' + m.id + '"' + (m.enabled ? " checked" : "") + "> " +
            '<button class="btn btn-sm btn-red mon-del" data-id="' + m.id + '">Suppr.</button></td>';

        // Préférence de colonnes par table (persistée). `vis` est muté EN PLACE par le sélecteur.
        const colState = (key, cols) => {
            let vis;
            try { vis = JSON.parse(localStorage.getItem(key)); } catch (e) { /* */ }
            if (!Array.isArray(vis) || !vis.length) vis = cols.map((col) => col.k);
            vis = vis.filter((k) => cols.some((col) => col.k === k));   // ignore les clés inconnues
            return { vis, has: (k) => vis.includes(k),
                     save: () => { try { localStorage.setItem(key, JSON.stringify(vis)); } catch (e) { /* */ } } };
        };
        const evColState = colState("bt.switch_ports.sup_evcols", evCols);
        const monColState = colState("bt.switch_ports.sup_moncols", monCols);
        const isVis = (k) => evColState.has(k);
        const colMenuHtml = (cls, cols, state) =>
            '<details class="sup-colmenu"><summary class="btn btn-sm">Colonnes ▾</summary><div class="sup-colmenu-pop">' +
            cols.map((col) => '<label><input type="checkbox" class="' + cls + '" data-k="' + col.k + '"' +
                (state.has(col.k) ? " checked" : "") + "> " + esc(col.label) + "</label>").join("") +
            '</div></details>';
        const wireColMenu = (cls, state) => c.querySelectorAll("." + cls).forEach((cb) => cb.onchange = () => {
            const k = cb.dataset.k, i = state.vis.indexOf(k);
            if (cb.checked) { if (i < 0) state.vis.push(k); }
            else if (state.vis.length > 1) { if (i >= 0) state.vis.splice(i, 1); }
            else { cb.checked = true; return; }            // garde au moins une colonne affichée
            state.save(); paint();
        });

        // État de recherche / filtre / tri, local (réinitialisé à chaque ouverture).
        // `from`/`to` : bornes datetime-local « YYYY-MM-DDTHH:MM » comparées au ts des
        // événements à la minute près (inclusif des deux côtés). N'affectent que le journal.
        let q = "", mstate = "", sev = "", from = "", to = "", sortKey = "ts", sortDir = -1;
        const monMatch = (m) => {
            if (mstate === "alert" && m.breach !== true) return false;
            if (mstate === "ok" && m.breach !== false) return false;
            if (mstate === "on" && !m.enabled) return false;
            if (mstate === "off" && m.enabled) return false;
            if (!q) return true;
            return [m.switch_name, m.port, m.label, m.metric].some((v) => String(v || "").toLowerCase().includes(q));
        };
        const evMatch = (e) => {
            if (sev && e.severity !== sev) return false;
            const tsm = (e.ts || "").slice(0, 16);        // « YYYY-MM-DDTHH:MM » (précision minute)
            if (from && tsm < from) return false;
            if (to && tsm > to) return false;
            if (!q) return true;
            return [e.switch, e.port, e.detail, KIND[e.kind] || e.kind].some((v) => String(v || "").toLowerCase().includes(q));
        };
        const sevRank = { error: 0, warn: 1, info: 2 };
        const evSorted = () => evs.filter(evMatch).sort((a, b) => {
            let va, vb;
            if (sortKey === "switch") { va = (a.switch || "").toLowerCase(); vb = (b.switch || "").toLowerCase(); }
            else if (sortKey === "severity") { va = sevRank[a.severity] != null ? sevRank[a.severity] : 9; vb = sevRank[b.severity] != null ? sevRank[b.severity] : 9; }
            else if (sortKey === "kind") { va = (KIND[a.kind] || a.kind || "").toLowerCase(); vb = (KIND[b.kind] || b.kind || "").toLowerCase(); }
            else if (sortKey === "detail") { va = (a.detail || "").toLowerCase(); vb = (b.detail || "").toLowerCase(); }
            else { va = a.ts || ""; vb = b.ts || ""; }
            return va < vb ? -sortDir : va > vb ? sortDir : 0;
        });
        const arrow = (k) => sortKey === k ? (sortDir > 0 ? " ▲" : " ▼") : "";

        c.innerHTML =
            '<div class="mdl-head"><button class="btn sup-back" type="button">← Retour</button>' +
            '<h3 style="margin:0">Supervision — parc</h3></div>' +
            '<div class="mdl-filter"><input id="sup-search" type="search" placeholder="Rechercher (switch, port, métrique, détail)…">' +
            '<select id="sup-mstate"><option value="">Tous moniteurs</option>' +
            '<option value="alert">En alerte</option><option value="ok">OK</option>' +
            '<option value="on">Activés</option><option value="off">Désactivés</option></select>' +
            '<select id="sup-sev"><option value="">Toutes sévérités</option>' +
            '<option value="error">Erreur</option><option value="warn">Avertissement</option><option value="info">Info</option></select>' +
            '<span class="sup-range" title="Filtrer le journal sur une plage horaire">' +
            '<label for="sup-from">De</label><input id="sup-from" type="datetime-local">' +
            '<label for="sup-to">à</label><input id="sup-to" type="datetime-local">' +
            '<button class="btn btn-sm sup-range-clr" type="button" title="Effacer la plage">✕</button></span></div>' +
            // ── Alertes e-mail (opt-in) : délègue au service Mail de Bobi.Tools ──
            '<section class="sw-section"><div class="sw-section-head"><h4>Alertes e-mail</h4>' +
            '<span class="sw-section-sub">remonte les événements (panne / retour à la normale) par e-mail via le service Mail</span></div>' +
            '<div class="sw-detail-card" style="max-width:640px">' +
            '<label style="display:flex;align-items:center;gap:8px;margin-bottom:8px">' +
            '<input type="checkbox" class="ios-toggle" id="sup-mail-on"' + (alertCfg.enabled ? " checked" : "") + '>' +
            ' Envoyer les alertes par e-mail</label>' +
            '<label style="display:block;font-size:.82em;margin-bottom:4px">Destinataires ' +
            '<span class="muted">(séparés par des virgules ; vide = destinataires par défaut du service)</span></label>' +
            '<input type="text" id="sup-mail-to" style="width:100%;box-sizing:border-box" ' +
            'placeholder="ex. noc@example.org" value="' + esc(alertCfg.to || "") + '">' +
            '<div style="margin-top:8px;display:flex;gap:8px;align-items:center">' +
            '<button class="btn btn-sm" id="sup-mail-save" type="button">Enregistrer</button>' +
            '<button class="btn btn-sm" id="sup-mail-test" type="button">Envoyer un test</button>' +
            '<span class="muted" id="sup-mail-msg" style="font-size:.8em"></span></div>' +
            (alertCfg.wired ? "" :
             '<div class="muted" style="font-size:.8em;margin-top:8px;color:var(--status-warning-fg)">' +
             '⚠ Le token du service Mail n\'est pas injecté dans ce conteneur. Renseignez « Token (outils Docker) » ' +
             'dans Réglages → Mail, puis redéployez l\'outil (Réglages → Plugins).</div>') +
            '</div></section>' +
            '<section class="sw-section"><div class="sw-section-head"><h4>Moniteurs actifs</h4>' +
            '<span class="sw-section-sub">surveillance opt-in — s\'active depuis le détail d\'un port (« 🔔 Surveiller »)</span>' +
            '<span class="sw-section-sub sup-count" id="sup-mcount"></span></div>' +
            '<div class="sw-actions">' + colMenuHtml("sup-moncol", monCols, monColState) + "</div>" +
            '<div id="sup-mons"></div></section>' +
            '<section class="sw-section"><div class="sw-section-head"><h4>Journal d\'événements</h4>' +
            '<span class="sw-section-sub">niveau 1 auto (joignabilité, 30 s) + seuils des moniteurs</span>' +
            '<span class="sw-section-sub sup-count" id="sup-ecount"></span></div>' +
            '<div class="sw-actions">' + colMenuHtml("sup-evcol", evCols, evColState) +
            '<button class="btn btn-red ev-clear" type="button">Effacer le journal</button></div>' +
            '<div id="sup-evs"></div></section>';

        const paint = () => {
            const ms = mons.filter(monMatch);
            const monVisible = monCols.filter((col) => monColState.has(col.k));
            $("#sup-mons").innerHTML = ms.length
                ? '<table class="sw-tbl"><thead><tr>' + monVisible.map((col) => "<th>" + esc(col.label) + "</th>").join("") + "<th></th></tr></thead><tbody>" +
                  ms.map((m) => "<tr>" + monVisible.map((col) => col.cell(m)).join("") + monActions(m) + "</tr>").join("") + "</tbody></table>"
                : '<div class="sw-empty">' + (mons.length ? "Aucun moniteur ne correspond aux filtres." : "Aucun moniteur. Ouvre un port → « 🔔 Surveiller… » pour en créer un.") + "</div>";
            $("#sup-mcount").textContent = mons.length ? ms.length + " / " + mons.length : "";
            const es = evSorted();
            const visible = evCols.filter((col) => isVis(col.k));
            const thead = "<tr>" + visible.map((col) => col.sort
                ? '<th class="sup-sort" data-k="' + col.k + '">' + esc(col.label) + arrow(col.k) + "</th>"
                : "<th>" + esc(col.label) + "</th>").join("") + "</tr>";
            $("#sup-evs").innerHTML = es.length
                ? '<table class="sw-tbl"><thead>' + thead + "</thead><tbody>" +
                  es.map((e) => "<tr>" + visible.map((col) => col.cell(e)).join("") + "</tr>").join("") + "</tbody></table>"
                : '<div class="sw-empty">' + (evs.length ? "Aucun événement ne correspond aux filtres." : "Aucun événement pour l'instant.") + "</div>";
            $("#sup-ecount").textContent = evs.length ? es.length + " / " + evs.length : "";
            // (Re)câblage des handlers par-ligne après chaque réécriture des tbodies.
            $("#sup-mons").querySelectorAll(".mon-on").forEach((b) => b.onchange = async () => {
                try { await CTX.api("monitors/" + b.dataset.id, { body: { enabled: b.checked } }); }
                catch (e) { CTX.toast(e.message, "error"); b.checked = !b.checked; }
            });
            $("#sup-mons").querySelectorAll(".mon-del").forEach((b) => b.onclick = async () => {
                if (!confirm("Supprimer ce moniteur ?")) return;
                try { await CTX.api("monitors/" + b.dataset.id, { method: "DELETE" }); showSupervision(); }
                catch (e) { CTX.toast(e.message, "error"); }
            });
            $("#sup-evs").querySelectorAll(".sup-sort").forEach((th) => th.onclick = () => {
                const k = th.dataset.k;
                if (sortKey === k) sortDir = -sortDir; else { sortKey = k; sortDir = (k === "ts") ? -1 : 1; }
                paint();
            });
        };

        c.querySelector(".sup-back").onclick = renderCurrentView;
        c.querySelector(".ev-clear").onclick = async () => {
            if (!confirm("Effacer tout le journal d'événements ?")) return;
            try { await CTX.api("events", { method: "DELETE" }); showSupervision(); }
            catch (e) { CTX.toast(e.message, "error"); }
        };
        // ── Alertes e-mail : enregistrer / tester ──
        $("#sup-mail-save").onclick = async () => {
            try {
                await CTX.api("alerts", { body: { enabled: $("#sup-mail-on").checked, to: $("#sup-mail-to").value } });
                CTX.toast("Alertes enregistrées");
            } catch (e) { CTX.toast(e.message, "error"); }
        };
        $("#sup-mail-test").onclick = async () => {
            const msg = $("#sup-mail-msg"); msg.textContent = "envoi…";
            try {
                const r = await CTX.api("alerts/test", { body: { to: $("#sup-mail-to").value } });
                msg.textContent = (r.ok ? "✓ " : "✗ ") + (r.message || (r.ok ? "envoyé" : "échec"));
            } catch (e) { msg.textContent = "✗ " + (e.message || "échec"); }
        };
        const si = $("#sup-search"); si.oninput = () => { q = si.value.trim().toLowerCase(); paint(); };
        const sm = $("#sup-mstate"); sm.onchange = () => { mstate = sm.value; paint(); };
        const ss = $("#sup-sev"); ss.onchange = () => { sev = ss.value; paint(); };
        const sf = $("#sup-from"); sf.oninput = () => { from = sf.value; paint(); };
        const stq = $("#sup-to"); stq.oninput = () => { to = stq.value; paint(); };
        c.querySelector(".sup-range-clr").onclick = () => { from = to = ""; sf.value = ""; stq.value = ""; paint(); };
        wireColMenu("sup-evcol", evColState);
        wireColMenu("sup-moncol", monColState);
        paint();
    }

    async function saveForm(addAnother) {
        const body = formBody();
        if (!body.name) { CTX.toast("Nom requis.", "warning"); return; }
        try {
            let res;
            if (formMode === "edit") res = await CTX.api("switches/" + curId, { method: "PUT", body });
            else res = await CTX.api("switches", { body });
            if (addAnother && formMode !== "edit") {
                // Saisie en série : on garde emplacement/salle/baie/identifiants pré-remplis,
                // on vide le nom + l'unité + la description, formulaire ouvert.
                $("#f-name").value = ""; $("#f-unit").value = ""; $("#f-desc").value = "";
                await loadSwitches(res.id);
                $("#sw-form").hidden = false;
                CTX.toast("Ajouté — au suivant (nom, unité, description vidés).", "info");
                $("#f-name").focus();
            } else {
                hideForm();
                view = "switch";
                await loadSwitches(res.id || curId);
                CTX.toast("Switch enregistré.", "info");
            }
        } catch (e) { CTX.toast(e.message, "error"); }
    }

    // ── Gestion des modèles connus (catalogue : groupes de débit + image) ──
    function dispCell(m) {
        const lo = (m.low_label != null ? m.low_label : "10/25G"), hi = (m.high_label || "100G");
        const parts = [];
        if (m.access_max > 0 && lo) parts.push(esc(lo) + " : 1-" + m.access_max);
        if (m.uplink_max > m.access_max) parts.push(esc(hi) + " : " + (m.access_max + 1) + "-" + m.uplink_max);
        return parts.join(' <span class="muted">·</span> ') || '<span class="muted">—</span>';
    }
    async function showModels() {
        selPort = null;
        $("#sw-tabs").hidden = true;
        const c = $("#sw-content");
        c.innerHTML = '<div class="meta">Chargement des modèles…</div>';
        let data;
        try { data = await CTX.api("models"); }
        catch (e) { c.innerHTML = '<div class="sw-empty">Erreur : ' + esc(e.message) + "</div>"; return; }
        const vendorLabel = (v) => ({ cisco_nxos: "Cisco", cisco_ios: "Cisco Catalyst", snmp_generic: "SNMP", netgear: "Netgear", mikrotik_ros: "MikroTik", mikrotik_swos: "MikroTik SwOS", sim: "Sim" }[v] || v || "");
        const rows = data.models.map((m) => {
            const search = [m.label, m.key, m.vendor, vendorLabel(m.vendor)].join(" ").toLowerCase();
            return '<tr class="mdl-row" data-vendor="' + esc(m.vendor || "") + '" data-search="' + esc(search) + '">' +
            "<td><strong>" + esc(m.label) + "</strong>" +
            (m.auto ? ' <span class="mdl-tag" title="Détecté automatiquement depuis un switch — à mapper">auto</span>' : "") +
            '<br><span class="muted">' + esc(m.key) + "</span></td>" +
            "<td>" + (m.vendor ? esc(vendorLabel(m.vendor)) : '<span class="muted">—</span>') + "</td>" +
            "<td>" + dispCell(m) + "</td>" +
            '<td><div class="mdl-drop" data-key="' + esc(m.key) + '">' + (m.has_image
                ? '<img class="mdl-thumb" alt="' + esc(m.label || m.key) + '" src="/api/tools/switch_ports/models/' + encodeURIComponent(m.key) + "/image?_=" + Date.now() + '">'
                : '<span class="mdl-drop-hint">Glisser une image<br>ou cliquer</span>') + "</div></td>" +
            "<td>" + (m.has_image ? '<button class="btn mdl-map" data-key="' + esc(m.key) + '">Mapper</button> ' : "") +
            '<button class="btn mdl-edit" data-key="' + esc(m.key) + '">Modifier</button> ' +
            '<button class="btn btn-red mdl-del" data-key="' + esc(m.key) + '">Suppr.</button></td></tr>';
        }).join("");
        const vendors = [...new Set(data.models.map((m) => m.vendor).filter(Boolean))].sort();
        const vendorOpts = '<option value="">Toutes les marques</option>' +
            vendors.map((v) => '<option value="' + esc(v) + '">' + esc(vendorLabel(v)) + "</option>").join("");
        c.innerHTML =
            '<div class="mdl-head"><button class="btn mdl-back" type="button">← Retour</button><h3 style="margin:0">Modèles connus</h3>' +
            '<span class="sw-spacer"></span>' +
            '<button class="btn mdl-export" type="button" title="Exporter le catalogue complet, images comprises">Exporter</button> ' +
            '<button class="btn mdl-import" type="button" title="Importer un catalogue : on choisit ce qu\'on reprend">Importer…</button></div>' +
            '<div class="mdl-filter"><input id="mdl-search" type="search" placeholder="Rechercher (modèle, clé, marque)…">' +
            '<select id="mdl-vfilter">' + vendorOpts + "</select>" +
            '<span class="muted" id="mdl-count"></span></div>' +
            '<table class="sw-tbl"><thead><tr><th>Modèle</th><th>Marque</th><th>Groupes de ports</th><th>Image</th><th></th></tr></thead><tbody>' +
            rows + "</tbody></table>" +
            '<div class="mdl-form"><h4 style="margin:14px 0 8px">Ajouter / mettre à jour un modèle</h4>' +
            '<div class="mdl-grid">' +
            "<label>Clé <span class=\"muted\">(texte présent dans le modèle, ex. 93240YC-FX2)</span></label><input id=\"mdl-key\" type=\"text\">" +
            "<label>Libellé</label><input id=\"mdl-label\" type=\"text\">" +
            '<label>Marque</label><select id="mdl-vendor">' +
            '<option value="">— (non précisé)</option>' +
            '<option value="cisco_nxos">Cisco</option>' +
            '<option value="cisco_ios">Cisco Catalyst</option>' +
            '<option value="netgear">Netgear</option>' +
            '<option value="mikrotik_ros">MikroTik</option>' +
            '<option value="mikrotik_swos">MikroTik SwOS</option>' +
            '<option value="sim">Sim</option></select>' +
            "<label>Types de ports <span class=\"muted\">(ex. <code>1-48 Eth, 49-52 SFP, 53-60 QSFP×4</code> — le <code>×4</code> dit les voies par cage ; vide = déduit automatiquement)</span></label>" +
            "<input id=\"mdl-ptypes\" type=\"text\" placeholder=\"vide = déduit du nom du port, puis du média\">" +
            "<label>Groupe bas — débit</label><input id=\"mdl-lowlabel\" type=\"text\" placeholder=\"10/25G\">" +
            "<label>Groupe bas — dernier port</label><input id=\"mdl-acc\" type=\"number\">" +
            "<label>Groupe haut — débit</label><input id=\"mdl-highlabel\" type=\"text\" placeholder=\"100G\">" +
            "<label>Groupe haut — dernier port</label><input id=\"mdl-up\" type=\"number\">" +
            '</div><button class="btn btn-green mdl-save" type="button">Enregistrer le modèle</button>' +
            '<div class="muted" style="margin-top:6px">Deux groupes de débit : bas = ports 1…N, haut = ports N+1…M. Ex. 93240YC-FX2 : 10/25G jusqu\'à 48, 100G jusqu\'à 60.</div></div>';
        c.querySelector(".mdl-back").onclick = () => renderCurrentView();
        c.querySelector(".mdl-save").onclick = saveModel;
        const applyFilter = () => {
            const q = ($("#mdl-search").value || "").trim().toLowerCase();
            const vf = $("#mdl-vfilter").value || "";
            let shown = 0;
            c.querySelectorAll("tr.mdl-row").forEach((tr) => {
                const ok = (!q || tr.dataset.search.includes(q)) && (!vf || tr.dataset.vendor === vf);
                tr.style.display = ok ? "" : "none";
                if (ok) shown++;
            });
            $("#mdl-count").textContent = shown + " / " + data.models.length + " modèle" + (data.models.length > 1 ? "s" : "");
        };
        $("#mdl-search").oninput = applyFilter;
        $("#mdl-vfilter").onchange = applyFilter;
        applyFilter();
        c.querySelectorAll(".mdl-edit").forEach((b) => b.onclick = () => {
            const m = data.models.find((x) => x.key === b.dataset.key) || {};
            $("#mdl-key").value = m.key || ""; $("#mdl-label").value = m.label || "";
            $("#mdl-vendor").value = m.vendor || "";
            $("#mdl-acc").value = m.access_max || ""; $("#mdl-up").value = m.uplink_max || "";
            $("#mdl-lowlabel").value = (m.low_label != null ? m.low_label : ""); $("#mdl-highlabel").value = m.high_label || "";
            $("#mdl-ptypes").value = ptypesToText(m.port_types);
            $("#mdl-key").focus();
        });
        c.querySelectorAll(".mdl-del").forEach((b) => b.onclick = () => delModel(b.dataset.key));
        c.querySelectorAll(".mdl-map").forEach((b) => b.onclick = () => showMapEditor(data.models.find((x) => x.key === b.dataset.key)));
        const bx = c.querySelector(".mdl-export"); if (bx) bx.onclick = exportModels;
        const bi = c.querySelector(".mdl-import"); if (bi) bi.onclick = importModels;
        c.querySelectorAll(".mdl-drop").forEach((z) => {
            const key = z.dataset.key;
            z.onclick = () => pickImage(key);
            z.ondragover = (e) => { e.preventDefault(); z.classList.add("drag"); };
            z.ondragleave = () => z.classList.remove("drag");
            z.ondrop = (e) => {
                e.preventDefault(); z.classList.remove("drag");
                const f = e.dataTransfer.files && e.dataTransfer.files[0];
                if (f) uploadImageFile(key, f);
            };
        });
    }
    // Types de ports : « 1-48 Eth, 49-52 SFP, 53-60 QSFP ». Saisie en texte plutôt qu'en
    // tableau de champs — c'est un réglage d'expert, rare, et une ligne se relit d'un coup.
    // Il n'existe que parce que SwOS ne sait pas distinguer le SFP+ du QSFP : il rend un
    // nombre de ports optiques, et rien de plus.
    function ptypesToText(list) {
        return (list || []).map((p) => p.first + "-" + p.last + " " + p.type +
                                       (p.lanes > 1 ? "×" + p.lanes : "")).join(", ");
    }
    // « 53-60 QSFP×4 » : le suffixe dit combien de VOIES par cage. Une cage QSFP+ se présente
    // comme quatre ports consécutifs ; sans cette information le libellé les numéroterait 1 à 8
    // au lieu de 1.1 … 2.4, qui est ce que porte la sérigraphie. Le « x » latin est accepté
    // autant que le « × », personne n'ayant ce caractère sous les doigts.
    function ptypesFromText(txt) {
        const out = [];
        (txt || "").split(",").forEach((bout) => {
            const m = bout.trim().match(/^(\d+)\s*-\s*(\d+)\s+([A-Za-z0-9]+)(?:\s*[×xX*]\s*(\d+))?$/);
            if (!m) return;
            const e = { first: parseInt(m[1]), last: parseInt(m[2]), type: m[3] };
            if (m[4] && parseInt(m[4]) > 1) e.lanes = parseInt(m[4]);
            out.push(e);
        });
        return out;
    }

    // ── Changer l'adresse d'administration ──────────────────────────────────
    // Le geste coupe la liaison au moment où il s'applique : l'écran doit donc dire ce qui va
    // se passer AVANT, et proposer une issue APRÈS, parce qu'il n'y a pas de retour en arrière
    // à distance. On ne décide pas de l'inventaire à la place de l'opérateur quand la
    // vérification échoue — l'équipement peut être dans l'un ou l'autre état.
    function showMgmtAddress() {
        const s = cur();
        if (!s) { CTX.toast("Sélectionnez d'abord un switch.", "warning"); return; }
        const swos = (s.transport || "") === "swos";
        const html =
            '<div class="sw-modal"><div class="sw-modal-box">' +
            "<h3>Adresse d'administration — " + esc(s.name) + "</h3>" +
            '<p class="muted">Actuelle : <code>' + esc(s.host || "—") + "</code></p>" +
            '<label>Nouvelle adresse</label><input id="mg-ip" type="text" placeholder="192.0.2.11">' +
            '<label>Préfixe</label><input id="mg-pfx" type="number" min="1" max="32" value="24">' +
            (swos
                ? '<p class="muted">SwOS ne stocke pas de passerelle : sa configuration ne porte ' +
                  "que l'adresse. La joignabilité hors sous-réseau dépend du routeur.</p>"
                : '<label>Passerelle</label><input id="mg-gw" type="text" placeholder="192.0.2.254">') +
            '<p class="warn">⚠ La liaison sera coupée au moment du changement. L\'outil vérifie ' +
            "ensuite la nouvelle adresse pendant 25 secondes. Si elle ne répond pas, il faudra " +
            "la console de l'équipement.</p>" +
            '<div class="sw-modal-act"><button class="btn" id="mg-cancel">Annuler</button>' +
            '<button class="btn primary" id="mg-go">Changer l\'adresse</button></div>' +
            "</div></div>";
        const wrap = document.createElement("div");
        wrap.innerHTML = html;
        EL.appendChild(wrap.firstChild);
        $("#mg-cancel").onclick = () => $(".sw-modal").remove();
        $("#mg-go").onclick = () => applyMgmtAddress(s);
    }

    async function applyMgmtAddress(s) {
        const body = { address: $("#mg-ip").value.trim(),
                       prefix: parseInt($("#mg-pfx").value) || 24 };
        const gw = $("#mg-gw");
        if (gw && gw.value.trim()) body.gateway = gw.value.trim();
        if (!body.address) { CTX.toast("Adresse requise.", "warning"); return; }
        const bouton = $("#mg-go");
        bouton.disabled = true;
        bouton.textContent = "Application, puis vérification…";
        try {
            const r = await CTX.api("switches/" + s.id + "/mgmt-address", { body });
            $(".sw-modal").remove();
            if (r.verified) {
                CTX.toast("Adresse changée : " + r.to + " répond, la fiche est à jour.", "info");
                await loadSwitches(s.id);
            } else {
                // Ni succès ni échec établi : on rend la main plutôt que de trancher.
                const suite = confirm(
                    "L'équipement n'a pas répondu à " + r.to + " dans les 25 secondes.\n\n" +
                    "Il peut être à l'ancienne adresse (" + r.from + ") si le changement a " +
                    "échoué, ou à la nouvelle sans être joignable d'ici.\n\n" +
                    "Faire pointer la fiche vers " + r.to + " quand même ?");
                if (suite) {
                    await CTX.api("switches/" + s.id, { method: "PUT", body: { host: r.to } });
                    CTX.toast("Fiche basculée sur " + r.to + ".", "warning");
                }
                await loadSwitches(s.id);
            }
        } catch (e) {
            bouton.disabled = false;
            bouton.textContent = "Changer l'adresse";
            CTX.toast(e.message, "error");
        }
    }

    // ── Mise en service : les trois étapes à la suite ─────────────────────────────────
    // Adresse, VLAN, ports — toujours dans cet ordre, et c'est ce qui compte : l'adresse coupe
    // la liaison, et un plan de ports pose les ports dans des VLAN qu'il ne crée pas. Oublier
    // le gabarit est l'erreur qu'on fait vraiment, parce que rien ne la signale ensuite.
    async function showCommissioning() {
        const s = cur();
        if (!s) { CTX.toast("Sélectionnez d'abord un switch.", "warning"); return; }
        // Pas de setActiveTool : ce geste n'est plus une entrée d'outil mais une action de
        // l'onglet Configuration — aucun menu ne doit s'allumer.
        hideForm();
        stopPolling();
        $("#sw-tabs").hidden = true;
        const c = $("#sw-content");
        c.innerHTML = '<div class="meta">Chargement…</div>';
        let tpls = [], plans = [];
        try {
            tpls = (await CTX.api("templates")).templates || [];
            plans = (await CTX.api("port-plans")).plans || [];
        } catch (e) { c.innerHTML = '<div class="sw-msg-error">' + esc(e.message) + "</div>"; return; }

        const swos = (s.transport || "") === "swos";
        // Le bridge filtre-t-il les VLAN ? Sur RouterOS, sans `vlan-filtering`, l'étape 3 serait
        // écrite mais inerte : tous les ports resteraient en VLAN 1. On le dit AVANT de lancer,
        // pas au moment du refus — l'opérateur doit pouvoir aller l'activer d'abord.
        let filtre = null;
        if ((s.transport || "") === "ros_rest") {
            try { filtre = (await CTX.api("switches/" + s.id + "/vlan-filtering")).vlan_filtering; }
            catch (e) { filtre = null; }
        }
        c.innerHTML =
            '<div class="mdl-head"><button class="btn com-back" type="button">← Retour</button>' +
            '<h3 style="margin:0">Mettre en service — ' + esc(s.name) + "</h3></div>" +
            '<div class="nbx-banner">Les trois étapes à la suite, <b>dans cet ordre</b> : l\'adresse coupe la ' +
            "liaison, et un plan de ports <b>pose</b> les ports dans des VLAN qu\'il ne <b>crée</b> pas. " +
            "Chaque étape est facultative — laissez vide ce qui est déjà fait. " +
            "<b>Au premier échec, la suite est abandonnée</b> plutôt que d\'empiler les dégâts.</div>" +

            '<div class="com-etape"><h4>1 · Adresse d\'administration</h4>' +
            '<div class="muted">Actuelle : <code>' + esc(s.host || "—") + "</code></div>" +
            '<div class="sw-form-grid" style="margin-top:8px">' +
            "<label>Nouvelle adresse</label><input type=\"text\" id=\"com-ip\" placeholder=\"laisser vide = inchangée\">" +
            "<label>Préfixe</label><input type=\"number\" id=\"com-pfx\" min=\"1\" max=\"32\" value=\"24\">" +
            (swos ? "" : "<label>Passerelle</label><input type=\"text\" id=\"com-gw\" placeholder=\"192.0.2.254\">") +
            "</div>" +
            (swos ? '<div class="muted" style="margin-top:6px">SwOS ne stocke pas de passerelle.</div>' : "") +
            "</div>" +

            '<div class="com-etape"><h4>2 · Gabarit VLAN <span class="muted">crée les VLAN</span></h4>' +
            '<select id="com-tpl" style="min-width:320px"><option value="">— aucun (les VLAN existent déjà)</option>' +
            tpls.map((t) => '<option value="' + t.id + '">' + esc(t.name) + " · " +
                            ((t.vlans || []).length) + " VLAN</option>").join("") + "</select>" +
            '<label class="com-arm"><input type="checkbox" id="com-l3"> ' +
            "Poser aussi les <b>passerelles L3</b> (une @IP par VLAN) — <b>sur le cœur uniquement</b> : " +
            "sur un switch ordinaire, elles entrent en conflit avec le routeur qui les porte déjà</label>" +
            '<div id="com-couv" class="com-couv"></div></div>' +

            (filtre === false
                ? '<div class="nbx-banner">Le bridge de ce switch <b>ne filtre pas encore les VLAN</b> ' +
                  "(<code>vlan-filtering=no</code>) : dans cet état, la configuration VLAN est écrite mais " +
                  "<b>inerte</b>, et tous les ports restent en VLAN 1. L'outil <b>armera le filtrage " +
                  "après</b> avoir posé le plan — c'est l'ordre qui protège : tant que le bridge ne filtre " +
                  "pas, rien n'est appliqué, donc rien ne peut se couper ; armer en dernier ne coupe que ce " +
                  "qui n'a pas été déclaré." +
                  '<label class="com-arm"><input type="checkbox" id="com-arm" checked> ' +
                  "Armer <code>vlan-filtering</code> à la fin</label></div>"
                : "") +
            '<div class="com-etape"><h4>3 · Plan de ports <span class="muted">pose les ports</span></h4>' +
            '<select id="com-plan" style="min-width:320px"><option value="">— aucun</option>' +
            plans.map((pl) => '<option value="' + pl.id + '">' + esc(pl.name) + "</option>").join("") +
            "</select></div>" +

            '<div class="sw-actions" style="margin-top:14px">' +
            '<button class="btn btn-green com-go" type="button">Lancer la mise en service</button></div>' +
            '<div id="com-res"></div>';

        // La VÉRIFICATION QUI COMPTE : le gabarit choisi contient-il les VLAN du plan ? On le
        // dit avant d'écrire, pas après — c'est l'erreur que l'ordre seul ne protège pas.
        const couverture = () => {
            const t = tpls.find((x) => x.id === $("#com-tpl").value);
            const pl = plans.find((x) => x.id === $("#com-plan").value);
            const zone = $("#com-couv");
            if (!pl) { zone.innerHTML = ""; return; }
            const exiges = [...new Set((pl.roles || [])
                .flatMap((r) => r.role === "trunk" ? (r.all ? [] : (r.vlans || [])) : [r.vlan])
                .filter((v) => v !== undefined && v !== null))];
            if (!t) {
                zone.innerHTML = '<div class="com-warn">Ce plan exige les VLAN <b>' + exiges.join(", ") +
                    "</b>. Sans gabarit, ils doivent déjà exister sur le switch — sinon l'étape 3 sera refusée.</div>";
                return;
            }
            const dispo = new Set((t.vlans || []).map((v) => parseInt(v.id)));
            const manque = exiges.filter((v) => !dispo.has(parseInt(v)));
            zone.innerHTML = manque.length
                ? '<div class="com-warn">⚠ Ce gabarit <b>ne couvre pas</b> les VLAN <b>' + manque.join(", ") +
                  "</b> que le plan exige. L'étape 3 sera refusée : choisissez un autre gabarit.</div>"
                : '<div class="com-ok">✔ Ce gabarit couvre les ' + exiges.length + " VLAN exigés par le plan.</div>";
        };
        $("#com-tpl").onchange = couverture;
        $("#com-plan").onchange = couverture;
        c.querySelector(".com-back").onclick = () => { setActiveTool(null); tab = "configs"; renderTabs(); renderTab(); };
        c.querySelector(".com-go").onclick = () => lancerMiseEnService(s);
    }

    async function lancerMiseEnService(s) {
        const ip = $("#com-ip").value.trim(), gw = $("#com-gw"), tpl = $("#com-tpl").value, plan = $("#com-plan").value;
        if (!ip && !tpl && !plan) { CTX.toast("Rien à faire : renseignez au moins une étape.", "warning"); return; }
        const quoi = [ip ? "adresse → " + ip : null, tpl ? "gabarit VLAN" : null, plan ? "plan de ports" : null]
            .filter(Boolean).join(", ");
        if (!confirm("Mettre en service « " + s.name + " » :\n\n" + quoi +
                     "\n\nLa configuration du switch sera modifiée." +
                     (ip ? "\nLa liaison sera coupée le temps du changement d'adresse." : ""))) return;
        // L3 décoché par défaut : un switch de pélicase n'est pas un routeur, et poser trente
        // passerelles créerait trente doublons d'adresse avec celui qui les porte.
        const l3 = document.getElementById("com-l3");
        const body = { include_l3: !!(l3 && l3.checked) };
        if (ip) body.address = { address: ip, prefix: parseInt($("#com-pfx").value) || 24,
                                 gateway: gw && gw.value.trim() ? gw.value.trim() : undefined };
        if (tpl) body.template = tpl;
        if (plan) body.plan = plan;
        const arm = document.getElementById("com-arm");
        if (arm && !arm.checked) body.arm_vlan_filtering = false;
        const zone = () => document.getElementById("com-res");
        zone().innerHTML = '<div class="meta">Mise en service en cours…</div>';
        let r;
        try { r = await CTX.api("switches/" + s.id + "/commissioning", { body }); }
        catch (e) {
            // Le corps porte le bilan même en échec : on l'affiche plutôt qu'un message sec.
            try { r = JSON.parse(e.message); } catch (x) { r = null; }
            if (!r) { zone().innerHTML = '<div class="sw-msg-error">' + esc(e.message) + "</div>"; return; }
        }
        const lignes = (r.steps || []).map((e) =>
            '<tr><td>' + (e.ok ? '<span class="com-ok">✔</span>' : '<span class="com-warn">✘</span>') + "</td>" +
            "<td><strong>" + esc(e.label) + "</strong></td>" +
            '<td class="muted">' + esc(typeof e.detail === "object"
                ? (e.detail.error || JSON.stringify(e.detail).slice(0, 160)) : String(e.detail || "")) + "</td></tr>").join("");
        const rate = (r.steps || []).some((e) => !e.ok);
        zone().innerHTML = '<div class="nbx-banner' + (rate ? " warn" : "") + '">' +
            (rate ? "Interrompu : les étapes suivantes n'ont pas été tentées." : "Mise en service terminée.") + "</div>" +
            '<table class="sw-tbl"><tbody>' + lignes + "</tbody></table>";
        loadSwitches(s.id);
    }

    // ── Découverte MNDP : trouver un équipement dont on ignore l'adresse ──────────────
    // La question du terrain : « le switch est branché, mais quelle adresse a-t-il ? ». MikroTik
    // annonce sa présence en diffusion — c'est ce que Winbox écoute. On ne se connecte pas SANS
    // IP pour autant (le canal de Winbox ne porte ni l'API REST ni les points « .b ») : on
    // apprend l'adresse, ce qui suffit puisqu'un MikroTik neuf répond en 192.168.88.1.
    // Capacité de découverte, connue AVANT de proposer le bouton. Un menu qui mène à un écran
    // condamné apprend la limite après coup, à côté d'une liste vide qu'on prend pour une panne.
    let peutDecouvrir = null, motifDecouverte = "";
    async function sonderDecouverte() {
        try {
            const h = await CTX.api("health");
            peutDecouvrir = h.discover !== false;
            motifDecouverte = h.discover_hint || "";
        } catch (e) { peutDecouvrir = true; }     // dans le doute, on laisse essayer
        const b = $("#sw-discover");
        if (!b) return;
        b.disabled = !peutDecouvrir;
        b.classList.toggle("sw-menu-item-off", !peutDecouvrir);
        if (!peutDecouvrir) {
            b.title = motifDecouverte;
            b.innerHTML = 'Découvrir les équipements… <span class="sw-menu-why">indisponible ici</span>';
        }
    }

    async function showDiscover() {
        if (peutDecouvrir === false) { CTX.toast(motifDecouverte, "warning"); return; }
        setActiveTool("sw-discover");
        stopPolling();
        $("#sw-tabs").hidden = true;
        const c = $("#sw-content");
        c.innerHTML = '<div class="mdl-head"><button class="btn disc-back" type="button">← Retour</button>' +
            '<h3 style="margin:0">Découvrir les équipements</h3></div>' +
            '<div class="meta">Écoute du réseau pendant 5 secondes…</div>';
        c.querySelector(".disc-back").onclick = () => { setActiveTool(null); showDashboard(); };
        let d;
        try { d = await CTX.api("discover", { body: { seconds: 5 } }); }
        catch (e) {
            c.innerHTML = '<div class="mdl-head"><button class="btn disc-back" type="button">← Retour</button>' +
                '<h3 style="margin:0">Découvrir les équipements</h3></div>' +
                '<div class="nbx-banner warn">' + esc(e.message) + "</div>" +
                '<div class="sw-actions"><button class="btn btn-blue disc-terrain" type="button">Voir la version terrain</button></div>';
            c.querySelector(".disc-back").onclick = () => { setActiveTool(null); showDashboard(); };
            c.querySelector(".disc-terrain").onclick = showTerrain;
            return;
        }
        const trouves = d.found || [];
        const lignes = trouves.map((t) =>
            "<tr><td><strong>" + esc(t.identity || "(sans nom)") + "</strong>" +
            (t.known ? ' <span class="mdl-tag">déjà dans l\'inventaire</span>' : "") + "</td>" +
            '<td class="mono">' + esc(t.ip) + "</td>" +
            '<td class="mono">' + esc(t.mac || "") + "</td>" +
            "<td>" + esc(t.model || "") + (t.version ? ' <span class="muted">' + esc(t.version) + "</span>" : "") + "</td>" +
            "<td>" + (t.known
                ? '<span class="muted">' + esc(t.known_name || "") + "</span>"
                : '<button class="btn btn-green disc-add" data-ip="' + esc(t.ip) + '" data-name="' +
                  esc(t.identity || "") + '" data-model="' + esc(t.model || "") + '">Ajouter</button>') +
            "</td></tr>").join("");
        c.innerHTML =
            '<div class="mdl-head"><button class="btn disc-back" type="button">← Retour</button>' +
            '<h3 style="margin:0">Découvrir les équipements</h3>' +
            '<span class="sw-spacer"></span><button class="btn disc-again" type="button">Réécouter</button></div>' +
            '<div class="nbx-banner">Les MikroTik annoncent leur présence sur le réseau local — c\'est ce que ' +
            "Winbox écoute pour les lister. Utile quand un équipement est branché mais qu'on ignore son " +
            "adresse : un MikroTik sorti du carton répond en <code>192.168.88.1</code>. " +
            "<b>La découverte ne traverse pas les routeurs</b> : seul le segment où se trouve cette " +
            "machine est visible." + (d.error ? " <b>Écoute impossible :</b> " + esc(d.error) : "") + "</div>" +
            (lignes
                ? '<table class="sw-tbl"><thead><tr><th>Identité</th><th>Adresse</th><th>MAC</th>' +
                  "<th>Modèle</th><th></th></tr></thead><tbody>" + lignes + "</tbody></table>"
                // Quand l'écoute n'a PAS pu avoir lieu, envoyer vérifier le câble est un
                // contresens : rien n'a été écouté, le réseau n'y est pour rien.
                : (d.error
                    ? '<div class="sw-empty">Rien n\'a été écouté — voir ci-dessus.</div>'
                    : '<div class="sw-empty">Aucun équipement n\'a répondu. Vérifiez que le portable est bien ' +
                      "sur le même segment, et que rien ne bloque la diffusion.</div>"));
        c.querySelector(".disc-back").onclick = () => { setActiveTool(null); showDashboard(); };
        c.querySelector(".disc-again").onclick = showDiscover;
        c.querySelectorAll(".disc-add").forEach((b) => b.onclick = () => {
            // On pré-remplit le formulaire au lieu d'ajouter d'office : le transport et les
            // identifiants restent à choisir, et personne ne veut d'une fiche à moitié fausse.
            showForm("add");
            $("#f-name").value = b.dataset.name || b.dataset.model || b.dataset.ip;
            $("#f-host").value = b.dataset.ip;
            $("#f-transport").value = "ros_rest";
            onTransportChange();
            CTX.toast("Vérifiez le vendeur et saisissez les identifiants.", "info");
        });
    }

    // ── Version terrain : récupérer l'exécutable, ou apprendre à le fabriquer ──────────
    // L'app ne peut PAS construire ce binaire : PyInstaller ne compile pas pour macOS depuis
    // Linux, et il faut la machine cible de toute façon. Quelqu'un le construit une fois et le
    // dépose ici ; les autres le téléchargent sans savoir ce qu'est un terminal.
    const TERRAIN_OS = { macos: "macOS", linux: "Linux", windows: "Windows" };

    function octets(n) {
        return n > 1048576 ? (n / 1048576).toFixed(1) + " Mo"
             : n > 1024 ? Math.round(n / 1024) + " ko" : n + " o";
    }

    async function showTerrain() {
        setActiveTool("sw-terrain");
        stopPolling();
        $("#sw-tabs").hidden = true;
        const c = $("#sw-content");
        c.innerHTML = '<div class="meta">Chargement…</div>';
        let d;
        try { d = await CTX.api("terrain"); }
        catch (e) { c.innerHTML = '<div class="sw-msg-error">' + esc(e.message) + "</div>"; return; }
        const builds = d.builds || [], version = d.tool_version || "?";
        const parOs = {}; builds.forEach((b) => parOs[b.os] = b);

        const carte = (cle) => {
            const b = parOs[cle], perime = b && b.version && b.version !== version;
            return '<div class="terrain-carte">' +
                "<h4>" + esc(TERRAIN_OS[cle]) + "</h4>" +
                (b
                    ? '<div class="muted">version ' + esc(b.version) + " · " + octets(b.size) +
                      " · déposé le " + esc((b.at || "").replace("T", " à ").slice(0, 19)) + "</div>" +
                      (perime ? '<div class="terrain-vieux">L\'outil est en <b>' + esc(version) +
                                "</b> : cet exécutable ne porte pas les correctifs depuis. " +
                                "À reconstruire et redéposer.</div>" : "") +
                      '<div class="sw-actions"><a class="btn btn-green" href="/api/tools/switch_ports/terrain/' +
                      cle + '" download>Télécharger</a>' +
                      '<button class="btn btn-red terrain-del" data-os="' + cle + '">Retirer</button></div>'
                    : '<div class="muted">Aucun exécutable déposé.</div>' +
                      '<div class="sw-actions"><button class="btn terrain-up" data-os="' + cle + '">Déposer un exécutable…</button></div>') +
                "</div>";
        };

        c.innerHTML =
            '<div class="mdl-head"><button class="btn terrain-back" type="button">← Retour</button>' +
            '<h3 style="margin:0">Version terrain</h3></div>' +
            '<div class="nbx-banner">Un <b>exécutable autonome</b> de cet outil, à emporter sur un portable pour ' +
            "mettre un switch en service sur site : adresse, passerelle, gabarit VLAN, plan de ports. " +
            "On double-clique, un navigateur s'ouvre. <b>Ni Python ni Docker à installer.</b> " +
            "C'est le même code que celui qui tourne ici, donc le même comportement.</div>" +
            '<div class="terrain-grille">' + Object.keys(TERRAIN_OS).map(carte).join("") + "</div>" +
            '<div class="sw-group-head"><h3>Le fabriquer</h3><span>si aucun exécutable n\'est déposé pour votre système</span></div>' +
            '<div class="nbx-banner">Un exécutable se construit <b>sur la machine cible</b> — on ne fabrique pas ' +
            "un binaire macOS depuis un serveur Linux. <b>Rien à cloner</b> : le nécessaire se télécharge ici." +
            '<div class="sw-actions"><a class="btn btn-blue" href="/api/tools/switch_ports/terrain/sources" download>Télécharger les sources (.zip)</a></div>' +
            "Puis, sur la machine cible :" +
            '<pre class="terrain-code">unzip pilotage-switch-terrain-*.zip\ncd pilotage-switch-terrain/standalone\n./build.sh</pre>' +
            "Le résultat est dans <code>dist/pilotage-switch</code>. Déposez-le ici pour que les autres " +
            "n'aient plus à le refaire." +
            '<div class="terrain-note">⚠ À la première ouverture, macOS bloque un binaire non signé : ' +
            "<b>clic droit → Ouvrir</b> lève l'avertissement une fois pour toutes.</div></div>" +
            '<div class="nbx-banner warn"><b>L\'inventaire part vierge</b>, et c\'est voulu : les mots de passe ' +
            "d'administration seraient écrits en clair sur une machine qui sort du bâtiment. Pour en emporter " +
            "un, passez par l'export <b>sans mots de passe</b>. Et ce qui est fait sur le terrain ne remonte " +
            "pas tout seul — il faudra réimporter ou ressaisir au retour.</div>";

        c.querySelector(".terrain-back").onclick = () => { setActiveTool(null); showDashboard(); };
        c.querySelectorAll(".terrain-up").forEach((b) => b.onclick = () => terrainDepot(b.dataset.os, version));
        c.querySelectorAll(".terrain-del").forEach((b) => b.onclick = async () => {
            if (!confirm("Retirer l'exécutable " + TERRAIN_OS[b.dataset.os] + " ?")) return;
            try { await CTX.api("terrain/" + b.dataset.os, { method: "DELETE" }); showTerrain(); }
            catch (e) { CTX.toast(e.message, "error"); }
        });
    }

    function terrainDepot(systeme, version) {
        const inp = document.createElement("input");
        inp.type = "file";
        inp.onchange = async () => {
            const f = inp.files[0]; if (!f) return;
            if (f.size > 200 * 1024 * 1024) { CTX.toast("Fichier trop volumineux (max 200 Mo).", "error"); return; }
            CTX.toast("Envoi de " + octets(f.size) + "…", "info");
            const lecteur = new FileReader();
            lecteur.onload = async () => {
                try {
                    await CTX.api("terrain", { body: { os: systeme, version: version,
                                                       data: String(lecteur.result).split(",").pop() } });
                    CTX.toast("Exécutable déposé.", "info");
                    showTerrain();
                } catch (e) { CTX.toast(e.message, "error"); }
            };
            lecteur.readAsDataURL(f);
        };
        inp.click();
    }

    // ── Catalogue de modèles : porter les mappings d'une instance à l'autre ──
    // Les mappings de façade et leurs photos sont de la DONNÉE : ni le paquet .bobitool ni la
    // mise à jour inter-instances ne les emportent. Sans cet export, un calage patiemment fait
    // sur une photo serait à refaire sur chaque instance.
    async function exportModels() {
        try {
            const data = await CTX.api("models/export", { body: {} });
            const blob = new Blob([JSON.stringify(data, null, 2)], { type: "application/json" });
            const a = document.createElement("a");
            a.href = URL.createObjectURL(blob);
            a.download = "switch-models.json";
            document.body.appendChild(a); a.click(); a.remove();
            URL.revokeObjectURL(a.href);
            CTX.toast("Catalogue exporté : " + (data.count || 0) + " modèle(s), " +
                      (data.with_images || 0) + " avec image.", "info");
        } catch (e) { CTX.toast(e.message, "error"); }
    }

    function importModels() {
        const inp = document.createElement("input");
        inp.type = "file"; inp.accept = "application/json,.json";
        inp.onchange = async () => {
            const f = inp.files[0]; if (!f) return;
            let data;
            try { data = JSON.parse(await f.text()); }
            catch (e) { CTX.toast("Fichier JSON invalide.", "error"); return; }
            const list = Array.isArray(data) ? data : (data.models || []);
            if (!list.length) { CTX.toast("Aucun modèle dans le fichier.", "warning"); return; }
            let locaux = [];
            try { locaux = (await CTX.api("models")).models || []; } catch (e) { locaux = []; }
            const parCle = {};
            locaux.forEach((m) => parCle[m.key] = m);
            showImportModels(list, parCle);
        };
        inp.click();
    }

    // L'écran de revue : on ne décide RIEN à la place de l'opérateur. Chaque modèle se coche,
    // et là où les deux côtés ont une image on lui demande laquelle garder — écraser en
    // silence un calage fait à la main serait le plus sûr moyen de perdre son travail.
    function showImportModels(list, parCle) {
        const lignes = list.map((m, i) => {
            const loc = parCle[m.key];
            const conflit = !!(loc && loc.has_image && m.image_b64);
            return "<tr>" +
                '<td><input type="checkbox" class="im-pick" data-i="' + i + '" checked></td>' +
                "<td>" + esc(m.key) + '<div class="muted">' + esc(m.label || "") + "</div></td>" +
                "<td>" + (loc ? '<span class="muted">existe</span>' : "<b>nouveau</b>") + "</td>" +
                "<td>" + ((m.port_blocks || []).length ? (m.port_blocks || []).length + " bloc(s)" : '<span class="muted">—</span>') + "</td>" +
                "<td>" + (m.image_b64 ? "oui" : '<span class="muted">non</span>') + "</td>" +
                "<td>" + (conflit
                    ? '<label><input type="radio" name="im-img-' + i + '" value="incoming" checked> importée</label> ' +
                      '<label><input type="radio" name="im-img-' + i + '" value="local"> garder la mienne</label>'
                    : '<span class="muted">—</span>') + "</td>" +
                "</tr>";
        }).join("");
        const html = '<div class="sw-modal"><div class="sw-modal-box" style="width:min(860px,96vw)">' +
            "<h3>Importer des modèles — " + list.length + " dans le fichier</h3>" +
            '<div class="scroll"><table class="tbl"><thead><tr><th></th><th>Modèle</th><th>Ici</th>' +
            "<th>Mapping</th><th>Image</th><th>Si conflit d'image</th></tr></thead><tbody>" +
            lignes + "</tbody></table></div>" +
            '<div class="sw-modal-act"><button class="btn" id="im-cancel">Annuler</button>' +
            '<button class="btn primary" id="im-go">Importer la sélection</button></div>' +
            "</div></div>";
        const wrap = document.createElement("div");
        wrap.innerHTML = html;
        EL.appendChild(wrap.firstChild);
        $("#im-cancel").onclick = () => $(".sw-modal").remove();
        $("#im-go").onclick = async () => {
            const choisis = [], garder = {};
            EL.querySelectorAll(".im-pick").forEach((c) => {
                if (!c.checked) return;
                const i = parseInt(c.dataset.i), m = list[i];
                choisis.push(m);
                const r = EL.querySelector('input[name="im-img-' + i + '"]:checked');
                if (r) garder[m.key] = r.value;
            });
            if (!choisis.length) { CTX.toast("Rien de sélectionné.", "warning"); return; }
            try {
                const r = await CTX.api("models/import", { body: { models: choisis, keep_image: garder } });
                $(".sw-modal").remove();
                CTX.toast(r.added + " ajouté(s), " + r.updated + " mis à jour, " +
                          r.images + " image(s).", "info");
                showModels();
            } catch (e) { CTX.toast(e.message, "error"); }
        };
    }

    // ── Plans de ports : un objet de BIBLIOTHÈQUE ───────────────────────────
    // Un plan décrit un USAGE (« pélicase Tx ») et se transporte entre switchs qui le
    // partagent. Il vivait dans l'onglet d'un switch, ce qui laissait croire qu'il lui
    // appartenait — la confusion même que ce rangement corrige. Les gestes qui exigent un
    // switch (capturer, comparer) restent proposés, mais seulement quand il y en a un.
    function planResume(pl) {
        return (pl.roles || []).map((r) =>
            (r.first === r.last ? r.first : r.first + "–" + r.last) + " : " +
            (r.role === "trunk" ? (r.all ? "trunk tout" + ((r["except"] || []).length ? " sauf " + r["except"].join(",") : "")
                                          : "trunk " + (r.vlans || []).join(",") + (r.native ? " (nat " + r.native + ")" : ""))
                                : ({machine: "machine ", admin: "admin "}[r.role] || "patch ") + r.vlan)).join(" · ");
    }

    async function showPortPlans() {
        setActiveTool("sw-plans");
        stopPolling();
        $("#sw-tabs").hidden = true;
        const c = $("#sw-content");
        c.innerHTML = '<div class="meta">Chargement des plans de ports…</div>';
        let plans = [];
        try { plans = (await CTX.api("port-plans")).plans || []; }
        catch (e) { c.innerHTML = '<div class="sw-msg-error">' + esc(e.message) + "</div>"; return; }
        const sw = cur();
        const rows = plans.map((pl) =>
            "<tr><td><strong>" + esc(pl.name) + "</strong>" +
            (pl.note ? '<br><span class="muted">' + esc(pl.note) + "</span>" : "") + "</td>" +
            '<td class="muted">' + esc(planResume(pl)) + "</td>" +
            "<td>" + (sw ? '<button class="btn btn-blue plan-diff" data-id="' + pl.id + '" data-name="' + esc(pl.name) + '">Comparer à ' + esc(sw.name) + "</button> " : "") +
            '<button class="btn plan-edit" data-id="' + pl.id + '">Modifier</button> ' +
            '<button class="btn btn-red plan-del" data-id="' + pl.id + '">Suppr.</button></td></tr>').join("");
        c.innerHTML =
            '<div class="mdl-head"><button class="btn plans-back" type="button">← Retour</button>' +
            '<h3 style="margin:0">Plans de ports</h3></div>' +
            '<div class="sw-actions"><button class="btn btn-green plan-new" type="button">＋ Nouveau plan (vierge)</button> ' +
            (sw ? '<button class="btn plan-capture" type="button">Capturer depuis ' + esc(sw.name) + "</button>" : "") + "</div>" +
            '<div class="nbx-banner">Un plan dit <b>où sont les rôles</b> — « dans un pélicase Tx, le trunk est en 24 ». ' +
            "Il désigne les ports par <b>position</b>, jamais par nom : c'est ce qui le rend transportable d'un switch à " +
            "l'autre là où un profil ne l'est pas. Il s'attache à un <b>usage</b>, pas à un modèle. " +
            "On ne l'écrit pas sur le papier : on règle un équipement, puis on <b>capture</b> — les ports reviennent tous " +
            "en <i>patch</i>, à toi de marquer ceux qui sont câblés à une machine, car rien sur le fil ne le dit." +
            (sw ? "" : " <b>Aucun switch sélectionné</b> : capturer et comparer redeviennent possibles dès qu'on en choisit un.") +
            "</div>" +
            (rows ? '<table class="sw-tbl"><thead><tr><th>Plan</th><th>Rôles</th><th></th></tr></thead><tbody>' + rows + "</tbody></table>"
                  : '<div class="sw-empty">Aucun plan de ports.</div>');
        c.querySelector(".plans-back").onclick = () => { setActiveTool(null); showDashboard(); };
        c.querySelector(".plan-new").onclick = () => planEditor(null);
        const pcb = c.querySelector(".plan-capture");
        if (pcb) pcb.onclick = async () => {
            const nom = prompt("Nom de l'usage (ex. « Péli BridgeM Tx ») :", "");
            if (nom === null) return;
            try {
                const r = await CTX.api("switches/" + curId + "/port-plan/capture", { body: { name: (nom || "").trim() } });
                CTX.toast("Plan « " + r.name + " » capturé — marque les ports machine si besoin.", "info");
                planEditor(r.id);
            } catch (e) { CTX.toast(e.message, "error"); }
        };
        c.querySelectorAll(".plan-diff").forEach((b) => b.onclick = () => diffProfile(b.dataset.id, b.dataset.name, "plan"));
        c.querySelectorAll(".plan-edit").forEach((b) => b.onclick = () => planEditor(b.dataset.id));
        c.querySelectorAll(".plan-del").forEach((b) => b.onclick = async () => {
            if (!confirm("Supprimer ce plan de ports ?")) return;
            try { await CTX.api("port-plans/" + b.dataset.id, { method: "DELETE" }); showPortPlans(); }
            catch (e) { CTX.toast(e.message, "error"); }
        });
    }

    async function saveModel() {
        const body = { key: $("#mdl-key").value.trim(), label: $("#mdl-label").value.trim(),
            vendor: $("#mdl-vendor").value,
            access_max: parseInt($("#mdl-acc").value) || 0, uplink_max: parseInt($("#mdl-up").value) || 0,
            low_label: $("#mdl-lowlabel").value.trim(), high_label: $("#mdl-highlabel").value.trim(),
            port_types: ptypesFromText($("#mdl-ptypes").value) };
        if (!body.key) { CTX.toast("Clé requise.", "warning"); return; }
        try { await CTX.api("models", { body }); CTX.toast("Modèle enregistré.", "info"); showModels(); }
        catch (e) { CTX.toast(e.message, "error"); }
    }
    async function delModel(key) {
        if (!confirm("Supprimer le modèle « " + key + " » du catalogue ?")) return;
        try { await CTX.api("models/" + encodeURIComponent(key), { method: "DELETE" }); showModels(); }
        catch (e) { CTX.toast(e.message, "error"); }
    }
    function uploadImageFile(key, f) {
        if (!f.type || !f.type.startsWith("image/")) { CTX.toast("Fichier image attendu.", "error"); return; }
        if (f.size > 5 * 1024 * 1024) { CTX.toast("Image trop grande (max 5 Mo).", "error"); return; }
        const reader = new FileReader();
        reader.onload = async () => {
            try {
                await CTX.api("models/" + encodeURIComponent(key) + "/image",
                    { body: { data: reader.result, content_type: f.type } });
                CTX.toast("Image envoyée.", "info"); showModels();
            } catch (e) { CTX.toast(e.message, "error"); }
        };
        reader.readAsDataURL(f);
    }
    function pickImage(key) {
        const inp = document.createElement("input");
        inp.type = "file"; inp.accept = "image/*";
        inp.onchange = () => { const f = inp.files[0]; if (f) uploadImageFile(key, f); };
        inp.click();
    }

    // ── Éditeur de mapping (positionne des blocs de grille sur la photo) ──
    let mapKey = null, mapLabel = "", mapBlocks = [], mapActive = 0;

    function showMapEditor(m) {
        if (!m) return;
        mapKey = m.key; mapLabel = m.label || m.key;
        mapBlocks = (m.port_blocks || []).map((b) => Object.assign({}, b));
        if (!mapBlocks.length) {
            const acc = m.access_max || 48;
            mapBlocks = [{ first: 1, last: acc, rows: 2, cols: Math.max(1, Math.round(acc / 2)),
                order: "col", x: 0.05, y: 0.35, w: 0.6, h: 0.4 }];
        }
        mapActive = 0;
        renderMapEditor();
    }

    function renderMapEditor() {
        const c = $("#sw-content");
        const url = "/api/tools/switch_ports/models/" + encodeURIComponent(mapKey) + "/image";
        c.innerHTML =
            '<div class="mdl-head"><button class="btn map-back" type="button">← Retour</button>' +
            '<h3 style="margin:0">Mapper : ' + esc(mapLabel) + "</h3>" +
            '<button class="btn map-add" type="button">+ Bloc</button>' +
            '<button class="btn btn-green map-save" type="button">Enregistrer le mapping</button></div>' +
            '<div class="map-stage" id="map-stage"><img alt="' + esc(mapLabel) + '" src="' + url + '" draggable="false">' +
            '<div class="map-overlay" id="map-overlay"></div></div>' +
            '<div class="map-forms" id="map-forms"></div>' +
            '<div class="muted" style="margin-top:6px">Glisse un bloc pour le déplacer, la poignée ⤡ pour le redimensionner. ' +
            "Ajuste rangées / colonnes / sens jusqu'à ce que la grille numérotée se cale sur les ports.</div>";
        c.querySelector(".map-back").onclick = () => showModels();
        c.querySelector(".map-add").onclick = () => {
            mapBlocks.push({ first: 1, last: 12, rows: 2, cols: 6, order: "col", x: 0.3, y: 0.35, w: 0.2, h: 0.4 });
            mapActive = mapBlocks.length - 1; renderMapEditor();
        };
        c.querySelector(".map-save").onclick = saveMapping;
        layoutStage(); renderMapForms();
    }

    function layoutStage() {
        const ov = $("#map-overlay"); if (!ov) return;
        let html = "";
        mapBlocks.forEach((b, bi) => {
            html += '<div class="map-block' + (bi === mapActive ? " active" : "") + '" data-bi="' + bi + '" ' +
                'style="left:' + (b.x * 100) + "%;top:" + (b.y * 100) + "%;width:" + (b.w * 100) + "%;height:" + (b.h * 100) + '%">' +
                '<span class="map-block-tag">' + (bi + 1) + '</span><span class="map-resize" data-bi="' + bi + '">⤡</span></div>';
        });
        const b = mapBlocks[mapActive];
        if (b) blockGeom(b).forEach((cell) => {
            html += '<div class="map-cell" style="left:' + cell.left + "%;top:" + cell.top + "%;width:" + cell.w + "%;height:" + cell.h + '%">' + (b.first + cell.k) + "</div>";
        });
        ov.innerHTML = html;
        ov.querySelectorAll(".map-block").forEach((el) => {
            const bi = Number(el.dataset.bi);
            el.onpointerdown = (e) => { if (e.target.classList.contains("map-resize")) return; startMapDrag(e, bi, "move"); };
            el.onclick = () => { if (mapActive !== bi) { mapActive = bi; layoutStage(); renderMapForms(); } };
        });
        ov.querySelectorAll(".map-resize").forEach((el) => {
            el.onpointerdown = (e) => { e.stopPropagation(); startMapDrag(e, Number(el.dataset.bi), "resize"); };
        });
    }

    function startMapDrag(e, bi, mode) {
        e.preventDefault();
        mapActive = bi;
        const stage = $("#map-stage").getBoundingClientRect();
        const b = mapBlocks[bi], sx = e.clientX, sy = e.clientY, b0 = Object.assign({}, b);
        function move(ev) {
            const dx = (ev.clientX - sx) / stage.width, dy = (ev.clientY - sy) / stage.height;
            if (mode === "move") {
                b.x = Math.max(0, Math.min(1 - b.w, b0.x + dx));
                b.y = Math.max(0, Math.min(1 - b.h, b0.y + dy));
            } else {
                b.w = Math.max(0.03, Math.min(1 - b.x, b0.w + dx));
                b.h = Math.max(0.03, Math.min(1 - b.y, b0.h + dy));
            }
            layoutStage();
        }
        function up() { window.removeEventListener("pointermove", move); window.removeEventListener("pointerup", up); }
        window.addEventListener("pointermove", move); window.addEventListener("pointerup", up);
    }

    function renderMapForms() {
        const f = $("#map-forms"); if (!f) return;
        f.innerHTML = mapBlocks.map((b, bi) =>
            '<div class="map-bform' + (bi === mapActive ? " active" : "") + '" data-bi="' + bi + '">' +
            "<strong>Bloc " + (bi + 1) + "</strong> du port " +
            '<input type="number" class="mb-first" value="' + b.first + '"> au ' +
            '<input type="number" class="mb-last" value="' + b.last + '"> · ' +
            '<input type="number" class="mb-rows" value="' + b.rows + '" title="rangées"> rangées × ' +
            '<input type="number" class="mb-cols" value="' + b.cols + '" title="colonnes"> col · sens ' +
            '<select class="mb-order"><option value="col"' + (b.order !== "row" && b.order !== "colrev" ? " selected" : "") + ">colonnes (impair haut)</option>" +
            '<option value="colrev"' + (b.order === "colrev" ? " selected" : "") + ">colonnes (impair bas)</option>" +
            '<option value="row"' + (b.order === "row" ? " selected" : "") + ">rangées (1-N en haut)</option></select> " +
            // Les quatre familles, pas seulement cuivre/SFP : un bloc QSFP était impossible à
            // dessiner. La résolution passe par les plages « Types de ports » du modèle (cf.
            // portFamily) et retombe sur la classe physique quand elles ne sont pas saisies —
            // une seule vérité, celle qui sert déjà au libellé SW-P-08.
            '· classe <select class="mb-cls"><option value="">toutes</option>' +
            ["copper", "sfp", "sfp28", "qsfp"].map((v) =>
                '<option value="' + v + '"' + (b.cls === v ? " selected" : "") + ">" +
                ({copper: "cuivre", sfp: "SFP", sfp28: "SFP28", qsfp: "QSFP"}[v]) + "</option>").join("") +
            "</select> " +
            'motif <input class="mb-pat" value="' + esc(b.pat || "") + '" placeholder="ex. sfp" title="filtre optionnel sur le nom du port ; si classe ou motif est défini, le bloc cible ces ports (pas la plage n°)" style="width:74px"> ' +
            '<button class="btn btn-red mb-del" type="button">Suppr.</button></div>'
        ).join("");
        f.querySelectorAll(".map-bform").forEach((el) => {
            const bi = Number(el.dataset.bi), b = mapBlocks[bi];
            const upd = () => {
                b.first = parseInt(el.querySelector(".mb-first").value) || 1;
                b.last = parseInt(el.querySelector(".mb-last").value) || b.first;
                b.rows = Math.max(1, parseInt(el.querySelector(".mb-rows").value) || 1);
                b.cols = Math.max(1, parseInt(el.querySelector(".mb-cols").value) || 1);
                { const ov = el.querySelector(".mb-order").value; b.order = (ov === "row" || ov === "colrev") ? ov : "col"; }
                { const cv = el.querySelector(".mb-cls").value;
                  b.cls = ["copper", "sfp", "sfp28", "qsfp"].includes(cv) ? cv : ""; }
                b.pat = (el.querySelector(".mb-pat").value || "").trim();
                if (mapActive !== bi) mapActive = bi;
                layoutStage();
            };
            el.querySelectorAll("input,select").forEach((x) => x.onchange = upd);
            el.querySelector(".mb-del").onclick = (e) => {
                e.stopPropagation(); mapBlocks.splice(bi, 1);
                if (mapActive >= mapBlocks.length) mapActive = Math.max(0, mapBlocks.length - 1);
                renderMapEditor();
            };
        });
    }

    async function saveMapping() {
        try {
            const r = await CTX.api("models/" + encodeURIComponent(mapKey) + "/blocks", { body: { blocks: mapBlocks } });
            CTX.toast("Mapping enregistré (" + r.count + " bloc·s).", "info");
            showModels();
        } catch (e) { CTX.toast(e.message, "error"); }
    }

    // ── Topologie ──
    function fmtBps(b) {
        if (b == null) return "";
        b = Number(b);
        if (b >= 1e9) return (b / 1e9).toFixed(1) + " Gb/s";
        if (b >= 1e6) return (b / 1e6).toFixed(0) + " Mb/s";
        if (b >= 1e3) return (b / 1e3).toFixed(0) + " kb/s";
        return b + " b/s";
    }
    async function showTopology() {
        selPort = null; $("#sw-tabs").hidden = true;
        const c = $("#sw-content");
        c.innerHTML = '<div class="meta">Chargement de la topologie…</div>';
        let d;
        try { d = await CTX.api("topology"); }
        catch (e) { c.innerHTML = '<div class="sw-empty">Erreur : ' + esc(e.message) + "</div>"; return; }
        const nodes = d.nodes || [], edges = d.edges || [];
        const W = 760, H = 460, cx = W / 2, cy = H / 2, R = Math.min(W, H) / 2 - 70;
        const pos = {};
        nodes.forEach((n, i) => {
            const a = (nodes.length > 1 ? (2 * Math.PI * i / nodes.length) : 0) - Math.PI / 2;
            pos[n.id] = { x: cx + R * Math.cos(a), y: cy + R * Math.sin(a) };
        });
        const edgeSvg = edges.map((e) => {
            const pa = pos[e.a], pb = pos[e.b]; if (!pa || !pb) return "";
            const mx = (pa.x + pb.x) / 2, my = (pa.y + pb.y) / 2;
            const tp = [e.tx_bps != null ? "↑" + fmtBps(e.tx_bps) : "", e.rx_bps != null ? "↓" + fmtBps(e.rx_bps) : ""].filter(Boolean).join("  ");
            return '<line x1="' + pa.x.toFixed(1) + '" y1="' + pa.y.toFixed(1) + '" x2="' + pb.x.toFixed(1) + '" y2="' + pb.y.toFixed(1) +
                '" class="topo-edge' + (e.source === "manuel" ? " manual" : "") + '"/>' +
                '<text x="' + mx.toFixed(1) + '" y="' + (my - 4).toFixed(1) + '" class="topo-elabel">' + esc(tp || e.source) + "</text>" +
                ((e.a_port || e.b_port) ? '<text x="' + mx.toFixed(1) + '" y="' + (my + 11).toFixed(1) + '" class="topo-eports">' + esc((e.a_port || "?") + " ↔ " + (e.b_port || "?")) + "</text>" : "");
        }).join("");
        const nodeSvg = nodes.map((n) => {
            const p = pos[n.id], col = n.reachable === true ? "up" : n.reachable === false ? "down" : "unk";
            return '<g class="topo-node" data-id="' + n.id + '"><circle cx="' + p.x.toFixed(1) + '" cy="' + p.y.toFixed(1) +
                '" r="22" class="topo-dot ' + col + '"/><text x="' + p.x.toFixed(1) + '" y="' + (p.y + 38).toFixed(1) +
                '" class="topo-nlabel">' + esc(n.name) + "</text></g>";
        }).join("");
        const opts = nodes.map((n) => '<option value="' + n.id + '">' + esc(n.name) + "</option>").join("");
        c.innerHTML =
            '<div class="mdl-head"><button class="btn topo-home" type="button">← Parc</button>' +
            '<h3 style="margin:0">Topologie <span class="muted">(' + nodes.length + " switchs, " + edges.length + " liens)</span></h3>" +
            '<button class="btn topo-refresh" type="button" title="Re-découvrir (LLDP) + débit">↻ Rafraîchir</button></div>' +
            (nodes.length
                ? '<svg class="topo-svg" viewBox="0 0 ' + W + " " + H + '">' + edgeSvg + nodeSvg + "</svg>"
                : '<div class="sw-empty">Aucun switch.</div>') +
            '<div class="topo-legend muted">● joignable / injoignable · trait plein = découvert (CDP/LLDP) · pointillé = manuel · clic sur un nœud = ouvrir le switch</div>' +
            '<div class="topo-links"><h4 style="margin:14px 0 6px">Liens manuels</h4>' +
            '<div class="topo-addlink"><select id="tl-a">' + opts + '</select> port <input id="tl-ap" placeholder="Eth1/49">' +
            ' ↔ <select id="tl-b">' + opts + '</select> port <input id="tl-bp" placeholder="Eth1/50">' +
            ' <button class="btn btn-green tl-add" type="button">+ Ajouter</button></div>' +
            '<table class="sw-tbl" id="tl-table"></table></div>';
        c.querySelector(".topo-home").onclick = () => showDashboard();
        c.querySelector(".topo-refresh").onclick = async (e) => {
            const b = e.target; b.disabled = true; b.textContent = "…";
            try { await CTX.api("topology/refresh", { body: {} }); } catch (err) { CTX.toast(err.message, "error"); }
            showTopology();
        };
        c.querySelectorAll(".topo-node").forEach((g) => g.onclick = () => openSwitch(g.dataset.id));
        c.querySelector(".tl-add").onclick = addManualLink;
        renderManualLinks(nodes);
    }
    async function renderManualLinks(nodes) {
        const nameOf = (id) => { const n = nodes.find((x) => x.id === id); return n ? n.name : id; };
        let links = [];
        try { links = (await CTX.api("links")).links || []; } catch (e) { }
        const t = $("#tl-table");
        if (!t) return;
        t.innerHTML = "<tbody>" + (links.length
            ? links.map((l) => "<tr><td>" + esc(nameOf(l.a)) + ' <span class="muted">' + esc(l.a_port || "") + "</span> ↔ " +
                esc(nameOf(l.b)) + ' <span class="muted">' + esc(l.b_port || "") + "</span></td>" +
                '<td><button class="btn btn-red tl-del" data-id="' + l.id + '">Suppr.</button></td></tr>').join("")
            : '<tr><td class="muted">Aucun lien manuel.</td></tr>') + "</tbody>";
        t.querySelectorAll(".tl-del").forEach((b) => b.onclick = async () => {
            try { await CTX.api("links/" + b.dataset.id, { method: "DELETE" }); showTopology(); }
            catch (e) { CTX.toast(e.message, "error"); }
        });
    }
    async function addManualLink() {
        const body = { a: $("#tl-a").value, a_port: $("#tl-ap").value.trim(), b: $("#tl-b").value, b_port: $("#tl-bp").value.trim() };
        if (body.a === body.b) { CTX.toast("Choisissez deux switchs distincts.", "warning"); return; }
        try { await CTX.api("links", { body }); CTX.toast("Lien ajouté.", "info"); showTopology(); }
        catch (e) { CTX.toast(e.message, "error"); }
    }

    // ── Gabarits de configuration ──
    let tplEditing = null;

    async function showTemplates() {
        selPort = null; $("#sw-tabs").hidden = true;
        const c = $("#sw-content");
        c.innerHTML = '<div class="meta">Chargement…</div>';
        let data;
        try { data = await CTX.api("templates"); }
        catch (e) { c.innerHTML = '<div class="sw-empty">Erreur : ' + esc(e.message) + "</div>"; return; }
        const planLbl = (p) => p === "bureautique" ? "admin" : "métier";
        const all = data.templates;
        const isVar = (t) => !!t.parent || (t.site != null && t.netbox_site);
        const types = all.filter((t) => !isVar(t));
        const variantsOf = (tid) => all.filter((t) => isVar(t) && t.parent === tid);
        const orphanVars = all.filter((t) => isVar(t) && !types.some((x) => x.id === t.parent));
        const actions = (t, kind) =>
            '<td>' + (kind === "type"
                ? '<button class="btn btn-green tpl-decline" data-id="' + t.id + '">Décliner sur un site…</button> '
                // Ces deux-là nommaient la DESTINATION, pas l'acte — « → NetBox », « Switchs… » —
                // alors qu'ils écrivent, l'un dans le référentiel, l'autre sur du matériel. Un
                // bouton qui modifie quelque chose doit dire ce qu'il modifie.
                : '<button class="btn btn-orange tpl-push" data-id="' + t.id + '" title="Créer les VLAN, préfixes et groupe de cette variante dans NetBox">Écrire dans NetBox…</button> ' +
                  '<button class="btn btn-blue tpl-apply" data-id="' + t.id + '" title="Appliquer ce jeu de VLAN à un ou plusieurs switchs">Appliquer à des switchs…</button> ') +
            '<button class="btn tpl-dup" data-id="' + t.id + '" title="Créer un nouveau type à partir de celui-ci">⎘ Dupliquer</button> ' +
            '<button class="btn tpl-edit" data-id="' + t.id + '">Modifier</button> ' +
            '<button class="btn btn-red tpl-del" data-id="' + t.id + '">Suppr.</button></td>';
        const typeRow = (t) =>
            '<tr><td><strong>' + esc(t.name) + '</strong> <span class="mdl-tag">type</span></td>' +
            '<td>' + planLbl(t.plan) + "</td><td>" + (t.vlans || []).length + " VLAN</td>" + actions(t, "type") + "</tr>";
        const varRow = (t) =>
            '<tr><td style="padding-left:22px">↳ ' + esc(t.name) +
            ' <span class="muted">· site ' + esc(t.site) + " · " + esc(t.netbox_site || "?") + "</span></td>" +
            "<td>" + planLbl(t.plan) + "</td><td>" + (t.vlans || []).length + " VLAN</td>" + actions(t, "var") + "</tr>";
        let body = "";
        types.forEach((t) => { body += typeRow(t); variantsOf(t.id).forEach((v) => body += varRow(v)); });
        orphanVars.forEach((v) => body += varRow(v));
        c.innerHTML =
            '<div class="mdl-head"><button class="btn tpl-home" type="button">← Parc</button>' +
            '<h3 style="margin:0">Gabarits de configuration</h3>' +
            // « ⇄ NetBox » ne disait ni le sens de l'échange ni ce qu'on y ferait. L'écran qu'il ouvre
            // s'appelle « NetBox — import des VLAN » : le bouton le dit maintenant aussi. La double
            // flèche laissait même croire à une synchronisation, alors que NetBox est lu, jamais écrit
            // par ce chemin-là.
            '<button class="btn tpl-netbox" type="button" title="Connexion à NetBox, et import des VLAN d\'un site pour pré-remplir un gabarit">Importer depuis NetBox…</button>' +
            '<button class="btn btn-green tpl-new" type="button">+ Nouveau type</button></div>' +
            (all.length
                ? '<table class="sw-tbl"><thead><tr><th>Nom</th><th>Plan</th><th>VLAN</th><th></th></tr></thead><tbody>' + body + "</tbody></table>"
                : '<div class="sw-empty">Aucun gabarit. Créez un <b>type</b> (jeu de VLAN standard) avec « + Nouveau type », puis déclinez-le sur vos sites.</div>') +
            '<div class="muted" style="margin-top:8px">Un <b>type</b> = jeu de VLAN standard (métier/admin). Le <b>décliner sur un site</b> crée une variante ajustable, qu\'on écrit dans NetBox (VLAN + préfixes + groupe) ou qu\'on applique aux switchs.</div>';
        c.querySelector(".tpl-home").onclick = () => showDashboard();
        c.querySelector(".tpl-new").onclick = () => showTemplateEditor(null);
        c.querySelector(".tpl-netbox").onclick = () => showNetbox();
        const find = (b) => all.find((t) => t.id === b.dataset.id);
        c.querySelectorAll(".tpl-edit").forEach((b) => b.onclick = () => showTemplateEditor(find(b)));
        c.querySelectorAll(".tpl-del").forEach((b) => b.onclick = () => delTemplate(b.dataset.id));
        c.querySelectorAll(".tpl-apply").forEach((b) => b.onclick = () => showTemplateApply(find(b)));
        c.querySelectorAll(".tpl-decline").forEach((b) => b.onclick = () => declineToSite(find(b)));
        c.querySelectorAll(".tpl-push").forEach((b) => b.onclick = () => pushToNetbox(find(b)));
        c.querySelectorAll(".tpl-dup").forEach((b) => b.onclick = () => duplicateTemplate(find(b)));
    }

    async function duplicateTemplate(t) {
        // Duplique un gabarit en un NOUVEAU TYPE (sans site/parent) — base pour de nouveaux gabarits.
        const copy = { name: (t.name || "gabarit") + " (copie)", plan: t.plan || "metier",
            mask: t.mask || 24, gw_host: t.gw_host || 254, net_prefix: t.net_prefix,
            vlans: JSON.parse(JSON.stringify(t.vlans || [])), raw_cli: t.raw_cli || {} };
        try {
            const r = await CTX.api("templates", { body: copy });
            CTX.toast("Gabarit dupliqué.", "info");
            const data = await CTX.api("templates");
            showTemplateEditor(data.templates.find((x) => x.id === r.id));
        } catch (e) { CTX.toast(e.message, "error"); }
    }

    // ── Décliner un type sur un site → variante ──
    async function declineToSite(type) {
        const c = $("#sw-content");
        c.innerHTML = '<div class="meta">Chargement des sites NetBox…</div>';
        let sites = [];
        try { sites = (await CTX.api("netbox/sites")).sites || []; }
        catch (e) { c.innerHTML = '<div class="mdl-head"><button class="btn dec-back" type="button">← Gabarits</button></div><div class="sw-empty" style="color:var(--status-stopped-fg)">' + esc(e.message) + "</div>"; c.querySelector(".dec-back").onclick = showTemplates; return; }
        c.innerHTML =
            '<div class="mdl-head"><button class="btn dec-back" type="button">← Gabarits</button>' +
            '<h3 style="margin:0">Décliner « ' + esc(type.name) + " » (" + (type.plan === "bureautique" ? "admin" : "métier") + ') sur un site</h3></div>' +
            '<div class="mdl-grid" style="max-width:540px">' +
            "<label>Site NetBox</label><select id=\"dec-site\">" +
            sites.map((s) => '<option value="' + esc(s.slug) + '" data-num="' + (s.number != null ? s.number : "") + '" data-name="' + esc(s.name) + '">' +
                esc(s.name) + (s.number != null ? " (n° " + s.number + ")" : " (n° ?)") + "</option>").join("") + "</select>" +
            '<label>N° de site <span class="muted">(2ᵉ octet du plan)</span></label><input type="number" id="dec-num" min="0" max="255">' +
            "</div>" +
            '<div style="margin-top:10px"><button class="btn btn-green dec-do" type="button">Créer la variante</button></div>';
        const syncNum = () => { const o = $("#dec-site").selectedOptions[0]; $("#dec-num").value = o ? (o.dataset.num || "") : ""; };
        syncNum(); $("#dec-site").onchange = syncNum;
        c.querySelector(".dec-back").onclick = showTemplates;
        c.querySelector(".dec-do").onclick = async () => {
            const o = $("#dec-site").selectedOptions[0], num = parseInt($("#dec-num").value, 10);
            if (!o || isNaN(num)) { CTX.toast("Choisissez un site et un n° valide.", "warning"); return; }
            const variant = { name: type.name + " · " + o.dataset.name, plan: type.plan || "metier",
                parent: type.id, netbox_site: o.value, site: num, mask: type.mask || 24,
                vlans: JSON.parse(JSON.stringify(type.vlans || [])), raw_cli: type.raw_cli || {} };
            try {
                const r = await CTX.api("templates", { body: variant });
                CTX.toast("Variante créée — ajuste-la si besoin.", "info");
                const data = await CTX.api("templates");
                showTemplateEditor(data.templates.find((x) => x.id === r.id));
            } catch (e) { CTX.toast(e.message, "error"); }
        };
    }

    // ── Écrire une variante dans NetBox (dry-run → rapport → application) ──
    const PUSH_ETAT = { create: ["à créer", "up"], ok: ["déjà OK", "unk"], diff: ["écart", "warn"] };
    function renderPush(variant, d) {
        const c = $("#sw-content");
        const rows = (d.actions || []).map((a) => {
            const e = PUSH_ETAT[a.action] || [a.action, "unk"];
            const chk = a.action === "diff" ? '<input type="checkbox" class="push-appr" value="' + esc(a.key) + '">' : "";
            return "<tr><td>" + chk + "</td><td>" + esc(a.kind) + "</td><td>" + esc(a.label) +
                (a.detail ? ' <span class="muted">(' + esc(a.detail) + ")</span>" : "") +
                '</td><td><span class="dash-pill ' + e[1] + '">' + e[0] + "</span></td></tr>";
        }).join("");
        const sm = d.summary || {}, st = d.site || {};
        const hasWork = (sm.create || 0) > 0 || (sm.diff || 0) > 0;
        c.innerHTML =
            '<div class="mdl-head"><button class="btn push-back" type="button">← Gabarits</button>' +
            '<h3 style="margin:0">Écrire dans NetBox — ' + esc(variant.name) + "</h3></div>" +
            '<div class="nbx-banner">Site <b>' + esc(st.name || "?") + "</b> (n° " + esc(st.number) + ") · plan " +
            (d.plan === "bureautique" ? "admin" : "métier") + " · " +
            (sm.create || 0) + " à créer · " + (sm.ok || 0) + " déjà OK · " + (sm.diff || 0) + " écart(s)" +
            ((sm.diff || 0) ? " — coche ceux à <b>écraser</b>" : "") + "</div>" +
            '<table class="sw-tbl"><thead><tr><th></th><th>Type</th><th>Élément</th><th>État</th></tr></thead><tbody>' + rows + "</tbody></table>" +
            (hasWork ? '<div style="margin-top:10px"><button class="btn btn-orange push-do" type="button">Écrire dans NetBox</button></div>'
                     : '<div class="muted" style="margin-top:10px">Rien à écrire : tout est déjà conforme.</div>');
        c.querySelector(".push-back").onclick = showTemplates;
        const doBtn = c.querySelector(".push-do");
        if (doBtn) doBtn.onclick = async () => {
            const approve = [...c.querySelectorAll(".push-appr:checked")].map((x) => x.value);
            const nCreate = sm.create || 0;
            if (!confirm("Écrire dans NetBox : " + nCreate + " création(s)" +
                (approve.length ? " + " + approve.length + " mise(s) à jour" : "") + " sur le site " + (st.name || "") + " ?")) return;
            c.innerHTML = '<div class="meta">Écriture dans NetBox…</div>';
            try {
                const r = await CTX.api("netbox/push", { body: { template_id: variant.id, dry_run: false, approve } });
                renderPush(variant, r);   // ré-affiche l'état après écriture (tout doit passer en « déjà OK »)
                CTX.toast("Écriture NetBox terminée.", "info");
            } catch (e) { c.innerHTML = '<div class="mdl-head"><button class="btn push-back" type="button">← Gabarits</button></div><div class="sw-empty" style="color:var(--status-stopped-fg)">' + esc(e.message) + "</div>"; c.querySelector(".push-back").onclick = showTemplates; }
        };
    }
    async function pushToNetbox(variant) {
        const c = $("#sw-content");
        c.innerHTML = '<div class="meta">Analyse NetBox (lecture seule)…</div>';
        try {
            const d = await CTX.api("netbox/push", { body: { template_id: variant.id, dry_run: true } });
            renderPush(variant, d);
        } catch (e) {
            c.innerHTML = '<div class="mdl-head"><button class="btn push-back" type="button">← Gabarits</button></div><div class="sw-empty" style="color:var(--status-stopped-fg)">' + esc(e.message) + "</div>";
            c.querySelector(".push-back").onclick = showTemplates;
        }
    }

    // ── NetBox (source de vérité IPAM) : réglages + test + import lecture seule ──
    async function showNetbox() {
        selPort = null; $("#sw-tabs").hidden = true;
        const c = $("#sw-content");
        c.innerHTML = '<div class="meta">Chargement…</div>';
        let cfg = {};
        try { cfg = await CTX.api("netbox/config"); } catch (e) { /* config vide au 1er accès */ }
        c.innerHTML =
            '<div class="mdl-head"><button class="btn nbx-back" type="button">← Gabarits</button>' +
            '<h3 style="margin:0">NetBox — import des VLAN</h3></div>' +
            '<div class="nbx-banner">NetBox fait foi : on <b>lit</b> les VLAN + préfixes pour pré-remplir les gabarits (un par site). ' +
            "Aucune écriture n'est faite vers NetBox.</div>" +
            '<div class="mdl-grid" style="max-width:560px">' +
            '<label>URL NetBox</label><input type="text" id="nbx-url" placeholder="https://netbox.exemple.fr" value="' + esc(cfg.url || "") + '">' +
            '<label>Token API <span class="muted">(lecture seule conseillé)</span></label>' +
            '<input type="password" id="nbx-token" autocomplete="new-password" placeholder="' + (cfg.has_token ? "(inchangé si vide)" : "obligatoire") + '">' +
            '<label>Vérifier TLS</label><span><input type="checkbox" class="ios-toggle" id="nbx-tls"' + (cfg.verify_tls ? " checked" : "") + "></span>" +
            "</div>" +
            '<div style="margin-top:10px"><button class="btn btn-green nbx-save" type="button">Enregistrer</button> ' +
            '<button class="btn btn-blue nbx-test" type="button">Tester la connexion</button> ' +
            '<button class="btn btn-orange nbx-import" type="button">Importer (aperçu)</button></div>' +
            '<div id="nbx-out" style="margin-top:12px"></div>';
        c.querySelector(".nbx-back").onclick = () => showTemplates();
        c.querySelector(".nbx-save").onclick = saveNetbox;
        c.querySelector(".nbx-test").onclick = testNetbox;
        c.querySelector(".nbx-import").onclick = () => importNetbox(true);
    }
    async function saveNetbox() {
        const body = { url: $("#nbx-url").value.trim(), verify_tls: $("#nbx-tls").checked };
        const tok = $("#nbx-token").value;
        if (tok) body.token = tok;
        try { await CTX.api("netbox/config", { body }); CTX.toast("Réglages NetBox enregistrés.", "info"); $("#nbx-token").value = ""; }
        catch (e) { CTX.toast(e.message, "error"); }
    }
    async function testNetbox() {
        const out = $("#nbx-out");
        out.innerHTML = '<div class="meta">Test…</div>';
        await saveNetbox();
        try {
            const r = await CTX.api("netbox/test", { body: {} });
            out.innerHTML = '<div class="nbx-ok">✓ Connecté — NetBox ' + esc(r.netbox_version || "?") + "</div>";
        } catch (e) { out.innerHTML = '<div class="sw-empty" style="color:var(--status-stopped-fg)">' + esc(e.message) + "</div>"; }
    }
    async function importNetbox(preview, sites) {
        const out = $("#nbx-out");
        out.innerHTML = '<div class="meta">' + (preview ? "Lecture NetBox…" : "Import…") + "</div>";
        if (preview) await saveNetbox();
        try {
            const corps = { preview };
            if (!preview && sites) corps.sites = sites;
            const r = await CTX.api("netbox/import", { body: corps });
            if (!preview) {
                out.innerHTML = '<div class="nbx-ok">✓ Import terminé — ' + r.created + " créé(s), " + r.updated + " mis à jour.</div>";
                CTX.toast("Gabarits importés depuis NetBox.", "info");
                return;
            }
            const ct = r.counts || {}, s = r.stats || {};
            // Une case par site : NetBox décrit souvent bien plus de sites qu'on n'en exploite,
            // et les reprendre tous encombre le catalogue de gabarits qu'on n'appliquera jamais.
            // La colonne « Ici » dit ce qu'on écraserait — un gabarit ajusté à la main mérite
            // qu'on le sache avant de cocher, pas après.
            const tbl = (r.templates || []).map((t) =>
                '<tr><td><input type="checkbox" class="nbx-pick" data-site="' + esc(t.site) + '" checked></td>' +
                "<td><strong>" + esc(t.name) + "</strong></td><td>" + esc(t.site) + "</td><td>" +
                (t.vlans || []).length + " VLAN</td><td class=\"muted\">" + (t.net_prefix != null ? esc(t.net_prefix) : "—") + "." + esc(t.site) + ".vlan." + (t.gw_host || 254) + "/" + (t.mask || 24) +
                "</td><td>" + (t.existing
                    ? '<span class="muted">écrase « ' + esc(t.existing) + " »</span>"
                    : "<b>nouveau</b>") + "</td></tr>").join("");
            const anomalies = (s.anomalies || []);
            out.innerHTML =
                '<div class="muted" style="margin-bottom:6px">' + (ct.vlans || 0) + " VLAN, " + (ct.prefixes || 0) +
                " préfixes lus → <b>" + (ct.sites || 0) + "</b> gabarit(s) par site.<br>" +
                "Préfixes retenus : " + (s.linked || 0) + " liés + " + (s.unlinked || 0) +
                " non liés (VID = 3ᵉ octet). Ignorés : " + (s.skipped_supernet || 0) + " supernet/base, " +
                (s.skipped_other || 0) + " hors du plan déclaré.</div>" +
                (anomalies.length ? '<div class="nbx-banner" style="background:var(--status-warning-bg)">⚠ ' +
                    anomalies.length + " préfixe(s) où le 3ᵉ octet ≠ VID (vérifie côté NetBox) : " +
                    esc(anomalies.map((a) => a.prefix + " (vid " + a.vid + ")").join(", ")) + "</div>" : "") +
                (tbl ? '<table class="sw-tbl"><thead><tr><th><input type="checkbox" id="nbx-all" checked></th>' +
                       "<th>Gabarit</th><th>Site</th><th>VLAN</th><th>Adressage</th><th>Ici</th></tr></thead><tbody>" + tbl + "</tbody></table>"
                     : '<div class="sw-empty">Aucun préfixe &lt;octet&gt;.&lt;site&gt;.&lt;vlan&gt;.0/xx exploitable. Vérifiez le mapping NetBox.</div>') +
                (tbl ? '<div style="margin-top:10px"><button class="btn btn-orange nbx-do" type="button">Importer la sélection</button>' +
                       ' <span class="muted" id="nbx-cpt"></span></div>' : "");
            const cases = () => Array.from(out.querySelectorAll(".nbx-pick"));
            const coches = () => cases().filter((b) => b.checked).map((b) => parseInt(b.dataset.site));
            const majCpt = () => {
                const n = coches().length;
                const cpt = out.querySelector("#nbx-cpt");
                if (cpt) cpt.textContent = n + " site(s) sélectionné(s) sur " + cases().length;
            };
            const tout = out.querySelector("#nbx-all");
            if (tout) tout.onchange = () => { cases().forEach((b) => b.checked = tout.checked); majCpt(); };
            cases().forEach((b) => b.onchange = majCpt);
            majCpt();
            const doBtn = out.querySelector(".nbx-do");
            if (doBtn) doBtn.onclick = () => {
                const sites = coches();
                if (!sites.length) { CTX.toast("Aucun site sélectionné.", "warning"); return; }
                const ecrases = cases().filter((b) => b.checked)
                    .filter((b) => (r.templates || []).find((t) => String(t.site) === b.dataset.site && t.existing)).length;
                if (confirm("Importer " + sites.length + " gabarit(s) depuis NetBox ?" +
                            (ecrases ? "\n\n" + ecrases + " gabarit(s) existant(s) seront écrasés." : "")))
                    importNetbox(false, sites);
            };
        } catch (e) { out.innerHTML = '<div class="sw-empty" style="color:var(--status-stopped-fg)">' + esc(e.message) + "</div>"; }
    }

    async function delTemplate(id) {
        if (!confirm("Supprimer ce gabarit ?")) return;
        try { await CTX.api("templates/" + id, { method: "DELETE" }); showTemplates(); }
        catch (e) { CTX.toast(e.message, "error"); }
    }

    function showTemplateEditor(t) {
        tplEditing = t ? JSON.parse(JSON.stringify(t))
            : { name: "", net_prefix: null, gw_host: 254, mask: 24, vlans: [], raw_cli: { cisco_nxos: "", cisco_ios: "", mikrotik_ros: "" } };
        renderTemplateEditor();
    }
    function renderTemplateEditor() {
        const t = tplEditing, c = $("#sw-content");
        const vrows = (t.vlans || []).map((v, i) =>
            '<tr><td><input type="number" class="tv-id" value="' + (v.id != null ? v.id : "") + '" style="width:80px"></td>' +
            '<td><input type="text" class="tv-name" value="' + esc(v.name || "") + '"></td>' +
            '<td><button class="btn btn-red tv-del" data-i="' + i + '">×</button></td></tr>').join("");
        c.innerHTML =
            '<div class="mdl-head"><button class="btn tpl-back" type="button">← Gabarits</button>' +
            '<h3 style="margin:0">' + (t.id ? "Modifier" : "Nouveau") + ' gabarit</h3>' +
            '<button class="btn btn-green tpl-save" type="button">Enregistrer</button></div>' +
            '<div class="mdl-grid" style="max-width:520px">' +
            '<label>Nom</label><input type="text" id="t-name" value="' + esc(t.name || "") + '">' +
            '<label>Plan <span class="muted">(rôle et nom de groupe dans NetBox ; l\'adresse vient du 1ᵉʳ octet ci-dessous)</span></label>' +
            '<select id="t-plan"><option value="metier"' + (t.plan !== "bureautique" ? " selected" : "") + '>métier (Technique)</option>' +
            '<option value="bureautique"' + (t.plan === "bureautique" ? " selected" : "") + ">admin (Bureautique)</option></select>" +
            '<label>N° de site <span class="muted">(rempli par « décliner » ; vide pour un type)</span></label>' +
            '<input type="number" id="t-site" min="0" max="255" value="' + (t.site != null ? t.site : "") + '">' +
            '<label>1ᵉʳ octet du plan</label>' +
            '<input type="number" id="t-prefix" min="0" max="255" placeholder="non renseigné" value="' + (t.net_prefix != null ? t.net_prefix : "") + '">' +
            '<label>Octet passerelle</label><input type="number" id="t-gw" value="' + (t.gw_host != null ? t.gw_host : 254) + '">' +
            '<label>Masque (/n)</label><input type="number" id="t-mask" value="' + (t.mask != null ? t.mask : 24) + '">' +
            "</div>" +
            '<h4 style="margin:14px 0 6px">VLAN standard <span class="muted">' +
            (t.net_prefix != null
                ? "(passerelle = " + esc(t.net_prefix) + ".&lt;site&gt;.&lt;vlan&gt;." + (t.gw_host != null ? t.gw_host : 254) + ")"
                : "(1ᵉʳ octet non renseigné : les VLAN seront créés sans passerelle)") + "</span></h4>" +
            '<table class="sw-tbl"><thead><tr><th>ID VLAN</th><th>Nom</th><th></th></tr></thead><tbody id="t-vlans">' + vrows + "</tbody></table>" +
            '<button class="btn tpl-addvlan" type="button" style="margin-top:6px">+ VLAN</button>' +
            '<h4 style="margin:16px 0 6px">CLI personnalisé (optionnel) <span class="muted">— variable {{site}}</span></h4>' +
            '<div class="tpl-raw"><label>Cisco NX-OS</label><textarea id="t-raw-cisco" rows="3" spellcheck="false">' + esc((t.raw_cli || {}).cisco_nxos || "") + "</textarea></div>" +
            '<div class="tpl-raw"><label>Cisco Catalyst (IOS)</label><textarea id="t-raw-ios" rows="3" spellcheck="false">' + esc((t.raw_cli || {}).cisco_ios || "") + "</textarea></div>" +
            '<div class="tpl-raw"><label>MikroTik RouterOS <span class="muted">(non appliqué via REST)</span></label><textarea id="t-raw-ros" rows="3" spellcheck="false">' + esc((t.raw_cli || {}).mikrotik_ros || "") + "</textarea></div>";
        c.querySelector(".tpl-back").onclick = () => showTemplates();
        c.querySelector(".tpl-save").onclick = saveTemplate;
        c.querySelector(".tpl-addvlan").onclick = () => { commitTemplateFields(); tplEditing.vlans.push({ id: "", name: "" }); renderTemplateEditor(); };
        c.querySelectorAll(".tv-del").forEach((b) => b.onclick = () => { commitTemplateFields(); tplEditing.vlans.splice(Number(b.dataset.i), 1); renderTemplateEditor(); });
    }
    function commitTemplateFields() {
        const c = $("#sw-content");
        tplEditing.name = $("#t-name").value;
        tplEditing.plan = $("#t-plan") ? $("#t-plan").value : (tplEditing.plan || "metier");
        const siteRaw = $("#t-site").value.trim();
        tplEditing.site = siteRaw === "" ? null : (parseInt(siteRaw, 10));
        if (tplEditing.site != null && (isNaN(tplEditing.site) || tplEditing.site < 0 || tplEditing.site > 255)) tplEditing.site = null;
        tplEditing.gw_host = parseInt($("#t-gw").value) || 254;
        tplEditing.mask = parseInt($("#t-mask").value) || 24;
        tplEditing.raw_cli = { cisco_nxos: $("#t-raw-cisco").value, cisco_ios: $("#t-raw-ios").value, mikrotik_ros: $("#t-raw-ros").value };
        tplEditing.vlans = [...c.querySelectorAll("#t-vlans tr")].map((tr) => ({
            id: parseInt(tr.querySelector(".tv-id").value) || 0,
            name: tr.querySelector(".tv-name").value.trim(),
        })).filter((v) => v.id);
    }
    async function saveTemplate() {
        commitTemplateFields();
        if (!tplEditing.name.trim()) { CTX.toast("Nom requis.", "warning"); return; }
        try { await CTX.api("templates", { body: Object.assign({}, tplEditing) }); CTX.toast("Gabarit enregistré.", "info"); showTemplates(); }
        catch (e) { CTX.toast(e.message, "error"); }
    }

    function showTemplateApply(t) {
        const c = $("#sw-content");
        const sameSite = (s) => t.site != null && s.site != null && s.site !== "" && parseInt(s.site, 10) === t.site;
        const swrows = switches.map((s) =>
            '<label class="tpl-swrow"><input type="checkbox" class="tpl-sw" value="' + s.id + '"' + (sameSite(s) ? " checked" : "") + "> " +
            esc(s.name) + ' <span class="muted">' + esc(vlabel(s.transport)) + " · site " +
            (s.site != null && s.site !== "" ? esc(s.site) : '<b style="color:var(--status-stopped-fg)">non défini</b>') + "</span></label>"
        ).join("");
        const siteBanner = t.site != null
            ? '<div class="nbx-banner">Gabarit du <b>site ' + esc(t.site) + "</b> — les switchs du site sont pré-cochés (modifiable).</div>"
            : "";
        c.innerHTML =
            '<div class="mdl-head"><button class="btn tpl-back" type="button">← Gabarits</button>' +
            '<h3 style="margin:0">Appliquer : ' + esc(t.name) + "</h3></div>" + siteBanner +
            // ⚠ DÉCOCHÉE PAR DÉFAUT. Poser une passerelle par VLAN sur un switch qui n'est pas
            // le cœur crée un DOUBLON D'ADRESSE avec le routeur qui les porte déjà — et sur
            // trente VLAN, trente conflits. Le cas normal est de configurer un switch, pas de
            // lui donner le rôle de routeur : on ne coche que lorsqu'on sait pourquoi.
            '<label class="sw-chk" style="margin-bottom:8px"><input type="checkbox" class="ios-toggle" id="t-l3"> ' +
            "Poser aussi les passerelles L3 (une @IP " + (t.net_prefix != null ? esc(t.net_prefix) : "&lt;octet&gt;") + ".&lt;site&gt;.vlan." + (t.gw_host || 254) +
            " par VLAN) — <b>sur le cœur uniquement</b> : ailleurs, elles entrent en conflit avec " +
            "le routeur qui les porte déjà</label>" +
            '<div class="tpl-switches">' + (swrows || '<div class="muted">Aucun switch.</div>') + "</div>" +
            '<div style="margin-top:10px"><button class="btn btn-blue tpl-preview" type="button">Aperçu</button> ' +
            '<button class="btn btn-orange tpl-do" type="button">Appliquer…</button></div>' +
            '<div id="tpl-out" style="margin-top:12px"></div>';
        c.querySelector(".tpl-back").onclick = () => showTemplates();
        c.querySelector(".tpl-preview").onclick = () => applyOrPreview(t, false);
        c.querySelector(".tpl-do").onclick = () => applyOrPreview(t, true);
    }
    function selectedSwitchIds() {
        return [...$("#sw-content").querySelectorAll(".tpl-sw:checked")].map((x) => x.value);
    }
    async function applyOrPreview(t, doApply) {
        const ids = selectedSwitchIds();
        if (!ids.length) { CTX.toast("Sélectionnez au moins un switch.", "warning"); return; }
        const include_l3 = $("#t-l3").checked;
        const out = $("#tpl-out");
        if (!doApply) {
            out.innerHTML = '<div class="meta">Aperçu…</div>';
            let html = "";
            for (const id of ids) {
                const s = switches.find((x) => x.id === id);
                try {
                    const r = await CTX.api("templates/" + t.id + "/preview", { body: { switch: id, include_l3 } });
                    html += '<div class="tpl-prev"><div class="sw-cfg-title">' + esc(s.name) + " (" + esc(vlabel(s.transport)) +
                        ')</div><pre class="sw-cfg">' + esc(r.text || "(vide)") + "</pre></div>";
                } catch (e) {
                    html += '<div class="tpl-prev"><div class="sw-cfg-title">' + esc(s.name) +
                        '</div><pre class="sw-cfg" style="color:var(--status-stopped-fg)">' + esc(e.message) + "</pre></div>";
                }
            }
            out.innerHTML = html;
            return;
        }
        if (!confirm("Appliquer le gabarit « " + t.name + " » sur " + ids.length +
            " switch(s) ?\nLes commandes seront ÉCRITES sur les équipements.")) return;
        out.innerHTML = '<div class="meta">Application…</div>';
        try {
            const r = await CTX.api("templates/" + t.id + "/apply", { body: { switches: ids, include_l3 } });
            out.innerHTML = '<table class="sw-tbl"><thead><tr><th>Switch</th><th>Résultat</th></tr></thead><tbody>' +
                r.results.map((x) => "<tr><td>" + esc(x.name) + "</td><td>" +
                    (x.ok ? '<span class="dash-pill up">OK</span> ' + (x.simulated ? "(simulé) " : "") + (x.applied != null ? x.applied + " VLAN" : "")
                        + (x.warning ? ' <span class="muted" style="color:var(--status-warning-fg)">⚠ ' + esc(x.warning) + "</span>" : "")
                        : '<span class="dash-pill down">échec</span> ' + esc(x.error || (x.errors || []).join(" ; "))) +
                    "</td></tr>").join("") + "</tbody></table>";
            CTX.toast("Application terminée.", "info");
        } catch (e) { out.innerHTML = '<div class="sw-empty" style="color:var(--status-stopped-fg)">' + esc(e.message) + "</div>"; }
    }

    async function exportInventory() {
        const secrets = confirm("Inclure les mots de passe dans le fichier exporté ?\n\n" +
            "OK = oui (sauvegarde complète — fichier sensible à protéger)\n" +
            "Annuler = sans mots de passe (à ressaisir à l'import)");
        try {
            // POST, et non GET : l'export AVEC mots de passe doit passer par une méthode
            // mutative, seule soumise à la permission `tools.use` côté cœur. En GET, l'URL
            // livrait les identifiants d'administration du fabric à tout compte ayant accès
            // à l'outil, et restait rejouable depuis l'historique du navigateur.
            const data = await CTX.api("switches/export", { body: { secrets } });
            const blob = new Blob([JSON.stringify(data, null, 2)], { type: "application/json" });
            const a = document.createElement("a");
            a.href = URL.createObjectURL(blob);
            a.download = "switches-inventory.json";
            document.body.appendChild(a); a.click(); a.remove();
            URL.revokeObjectURL(a.href);
            CTX.toast("Inventaire exporté (" + (data.count || 0) + " switch" + (secrets ? ", avec mots de passe" : "") + ").", "info");
        } catch (e) { CTX.toast(e.message, "error"); }
    }

    function importInventory() {
        const inp = document.createElement("input");
        inp.type = "file"; inp.accept = "application/json,.json";
        inp.onchange = async () => {
            const f = inp.files[0]; if (!f) return;
            let data;
            try { data = JSON.parse(await f.text()); }
            catch (e) { CTX.toast("Fichier JSON invalide.", "error"); return; }
            const list = Array.isArray(data) ? data : (data.switches || []);
            if (!list.length) { CTX.toast("Aucun switch dans le fichier.", "warning"); return; }
            const replace = confirm(list.length + " switch(s) à importer.\n\n" +
                "OK = REMPLACER tout l'inventaire actuel\n" +
                "Annuler = AJOUTER aux switchs existants");
            try {
                const r = await CTX.api("switches/import", { body: { switches: list, mode: replace ? "replace" : "merge" } });
                CTX.toast("Importé : " + r.count + " switch (" + r.mode + ").", "info");
                view = "dashboard"; await loadSwitches();
            } catch (e) { CTX.toast(e.message, "error"); }
        };
        inp.click();
    }

    async function delSwitch() {
        if (!curId) return;
        const sw = switches.find((x) => x.id === curId);
        if (!confirm("Supprimer le switch « " + (sw ? sw.name : curId) + " » de l'inventaire ?")) return;
        try { await CTX.api("switches/" + curId, { method: "DELETE" }); curId = null; view = "dashboard"; await loadSwitches(); }
        catch (e) { CTX.toast(e.message, "error"); }
    }

    async function testSwitch() {
        if (!curId) return;
        CTX.toast("Test de connexion…", "info");
        try {
            const r = await CTX.api("switches/" + curId + "/test", { body: {} });
            CTX.toast("✅ " + (r.info || "OK"), "info");
        } catch (e) {
            CTX.toast("❌ " + e.message, "error");
            renderApiError(e);   // affiche l'encart « activer la NX-API » si fourni
        }
    }

    async function enableNxapi(btn) {
        if (!curId) return;
        if (btn) { btn.disabled = true; btn.textContent = "Activation en cours…"; }
        CTX.toast("Activation de la NX-API via SSH…", "info");
        try {
            await CTX.api("switches/" + curId + "/enable-nxapi", { body: {} });
            CTX.toast("✅ NX-API activée — passage en transport NX-API.", "info");
            await loadSwitches(curId);   // le transport a basculé en nxapi → reconnexion
        } catch (e) {
            CTX.toast("❌ " + e.message, "error");
            if (btn) { btn.disabled = false; btn.textContent = "⚡ Activer la NX-API via SSH"; }
        }
    }

    // ── Chargement d'un switch ───────────────────────────────
    function snapshotFrom(d) {
        return {
            ports: d.ports || [],
            caps: { ptp_supported: !!d.ptp_supported, poe_supported: !!d.poe_supported },
            capsList: d.capabilities || [], vendor: d.vendor || "",
            model: d.model || "", osVer: d.os_version || "",
            modelKey: d.model_key || "", hasImage: !!d.has_image,
            lowLabel: (d.low_label != null ? d.low_label : "10/25G"), highLabel: d.high_label || "100G",
            portBlocks: d.port_blocks || [], portTypes: d.port_types || [],
            stack: d.stack || [],
        };
    }
    function applySnapshot(s) {
        ports = s.ports; caps = s.caps; capsList = s.capsList; vendor = s.vendor;
        model = s.model; osVer = s.osVer; modelKey = s.modelKey; hasImage = s.hasImage;
        lowLabel = s.lowLabel; highLabel = s.highLabel; portBlocks = s.portBlocks;
        portTypes = s.portTypes || [];
        stack = s.stack || [];
    }
    function showPortsView() {
        renderTabs();
        if (tab === "ptp" && !caps.ptp_supported) tab = "ports";
        if (tab === "clock" && !capsList.includes("clock")) tab = "ports";
        if (tab === "poe" && !caps.poe_supported) tab = "ports";
        if (tab === "configs" && !capsList.includes("config_backup")) tab = "ports";
        renderTab();
    }

    // Stale-while-revalidate : on affiche INSTANTANÉMENT le dernier état connu du switch
    // (cache client), puis on rafraîchit en direct. Spinner seulement si jamais vu.
    // Écran affiché depuis la DERNIÈRE LECTURE CONNUE du serveur, en attendant la lecture live :
    // { depuis: horodatage de cette lecture, erreur: message si le switch n'a pas répondu }.
    // Une pile Catalyst lue en SSH demande plusieurs secondes ; l'écran restait vide tout ce
    // temps. On montre ce qu'on sait, en disant clairement que ce n'est pas l'état présent.
    let horsLigne = null;

    async function loadCurrent(opts) {
        opts = opts || {};
        stopPolling();
        selPort = null;
        const id = curId;
        horsLigne = null;                       // le bandeau d'un autre switch ne nous concerne pas
        const cached = portsBySwitch[id], haveCache = cached && !opts.fresh;
        let affiche = !!haveCache;
        if (haveCache) { applySnapshot(cached); showPortsView(); }
        else {
            if (!opts.fresh) {
                try {
                    const c = await CTX.api("switches/" + id + "/ports?cache=1");
                    if (curId !== id) return;                  // l'exploitant est passé à un autre switch
                    portsBySwitch[id] = snapshotFrom(c);
                    applySnapshot(portsBySwitch[id]);
                    horsLigne = { depuis: c.cached_at || "", erreur: "" };
                    lastUpdate = c.cached_at ? Date.parse(c.cached_at) : 0;
                    showPortsView();
                    affiche = true;
                } catch (e) { /* aucune lecture connue : on attend la lecture live */ }
            }
            if (!affiche && !opts.silent) $("#sw-content").innerHTML = '<div class="meta">Lecture du switch…</div>';
        }
        let d;
        try { d = await CTX.api("switches/" + id + "/ports" + (opts.fresh ? "?fresh=1" : "")); }
        catch (e) {
            if (curId !== id) return;
            if (!affiche) { $("#sw-tabs").hidden = true; renderApiError(e); return; }
            if (horsLigne) { horsLigne.erreur = e.message || "pas de réponse"; updateFreshness(); }
            startPolling(); return;   // garde l'affichage en cache, retentera au prochain tick
        }
        if (curId !== id) return;
        const depuisCache = !!horsLigne;
        horsLigne = null;
        portsBySwitch[curId] = snapshotFrom(d);
        applySnapshot(portsBySwitch[curId]);
        lastUpdate = Date.now();
        if (haveCache && !depuisCache && tab === "ports") { refreshPortStates(); updateFreshness(); }  // en place, pas de flash
        else showPortsView();
        startPolling();
    }

    // ── Rafraîchissement par paliers ─────────────────────────
    // 10 s : états des ports (1 appel léger « show interface status »). 1 s : interface
    // sélectionnée (débit + transceiver/DOM). Aucun re-render complet (mise à jour en place).
    function startPolling() {
        stopPolling();
        if (tab !== "ports") return;
        listTimer = setInterval(listRefresh, 10000);
        liveTimer = setInterval(liveRefresh, 1000);
    }
    function stopPolling() {
        if (listTimer) { clearInterval(listTimer); listTimer = null; }
        if (liveTimer) { clearInterval(liveTimer); liveTimer = null; }
    }

    async function listRefresh() {            // palier 10 s : couleurs/états des ports
        if (view !== "switch" || tab !== "ports" || !curId) return;
        let d;
        try { d = await CTX.api("switches/" + curId + "/ports"); } catch (e) { return; }
        const selName = (selPort != null && ports[selPort]) ? ports[selPort].name : null;
        ports = d.ports || [];
        if (portsBySwitch[curId]) portsBySwitch[curId].ports = ports;
        if (d.stack) { stack = d.stack; if (portsBySwitch[curId]) portsBySwitch[curId].stack = stack; }
        horsLigne = null;                       // une lecture live a répondu : l'écran est à jour
        if (selName != null) { const i = ports.findIndex((p) => p.name === selName); if (i >= 0) selPort = i; }
        lastUpdate = Date.now();
        updateFreshness();
        refreshPortStates();
    }

    async function liveRefresh() {            // palier 1 s : interface sélectionnée uniquement
        if (liveInFlight || view !== "switch" || tab !== "ports" || selPort == null || !ports[selPort]) return;
        const ae = document.activeElement;
        if (ae && $("#sw-content").contains(ae) && /INPUT|TEXTAREA/.test(ae.tagName)) return;  // pas pendant la saisie
        liveInFlight = true;
        try { await loadPortStats(ports[selPort].name); } finally { liveInFlight = false; }
    }

    // Recolore les boutons de port existants (faceplate / liste / photo) sans rebuild.
    function refreshPortStates() {
        if (!EL) return;
        EL.querySelectorAll("[data-i]").forEach((el) => {
            const p = ports[Number(el.dataset.i)];
            if (!p) return;
            const st = portState(p), sel = (Number(el.dataset.i) === selPort);
            if (el.classList.contains("sw-pport")) el.className = "sw-pport " + st + (p.uplink ? " uplink" : "") + (p.trunk ? " trunk" : "") + (sel ? " sel" : "");
            else if (el.classList.contains("sw-port")) el.className = "sw-port " + st + (p.trunk ? " trunk" : "") + (sel ? " sel" : "");
            else if (el.classList.contains("sw-zone")) { el.classList.remove("up", "down", "off"); el.classList.add(st); el.classList.toggle("trunk", !!p.trunk); el.classList.toggle("sel", sel); }
        });
    }

    function freshnessHtml() {
        if (horsLigne) {
            const t = horsLigne.depuis ? new Date(Date.parse(horsLigne.depuis)) : null, q = (n) => String(n).padStart(2, "0");
            const auj = t && t.toDateString() === new Date().toDateString();
            const quand = !t ? "lecture précédente" : "lecture " + (auj ? "de " : "du " + q(t.getDate()) + "/" + q(t.getMonth() + 1) + " à ") +
                q(t.getHours()) + ":" + q(t.getMinutes()) + ":" + q(t.getSeconds());
            return '<span class="sw-fresh sw-stale" title="État affiché = dernière lecture connue, pas l\'état présent du switch">◌ hors ligne — ' +
                esc(quand) + (horsLigne.erreur ? " · le switch ne répond pas : " + esc(horsLigne.erreur) : " · lecture du switch en cours…") + "</span>";
        }
        if (!lastUpdate) return "";
        const d = new Date(lastUpdate), p = (n) => String(n).padStart(2, "0");
        return '<span class="sw-fresh" title="Dernière lecture du switch">● à jour ' +
            p(d.getHours()) + ":" + p(d.getMinutes()) + ":" + p(d.getSeconds()) + "</span>";
    }
    function updateFreshness() { const el = $("#sw-fresh"); if (el) el.innerHTML = freshnessHtml(); }

    function renderTabs() {
        const tabs = [["ports", "Ports"]];
        if (caps.ptp_supported) tabs.push(["ptp", "PTP"]);
        if (capsList.includes("clock")) tabs.push(["clock", "Horloge"]);
        if (caps.poe_supported) tabs.push(["poe", "PoE"]);
        if (capsList.includes("config_backup")) tabs.push(["configs", "Configuration"]);
        const bar = $("#sw-tabs"); bar.hidden = false;
        bar.innerHTML = tabs.map(([id, lbl]) =>
            '<button type="button" class="tab' + (id === tab ? " active" : "") + '" data-tab="' + id + '">' + lbl + "</button>").join("");
        bar.querySelectorAll(".tab").forEach((b) => b.onclick = () => { tab = b.dataset.tab; renderTabs(); renderTab(); startPolling(); });
    }

    function renderTab() {
        if (tab === "ports") return renderPortsTab();
        if (tab === "ptp") return renderPTP();
        if (tab === "clock") return renderClock();
        if (tab === "poe") return renderPoE();
        if (tab === "configs") return renderConfigs();
    }

    // ── Onglet Configs : snapshots de config par switch (sauver / défaut / rappeler) ──
    async function renderConfigs() {
        stopPolling();
        const c = $("#sw-content");
        c.innerHTML = '<div class="meta">Chargement des configs…</div>';
        let d;
        try { d = await CTX.api("switches/" + curId + "/configs"); }
        catch (e) { c.innerHTML = '<div class="sw-msg-error">' + esc(e.message) + "</div>"; return; }
        const list = d.configs || [], def = list.find((x) => x.is_default);
        let profs = [];
        try { profs = (await CTX.api("config-profiles?vendor=" + encodeURIComponent(vendor))).profiles || []; } catch (e) { /* aucun */ }
        const canSnap = capsList.includes("snapshot");
        const canFill = capsList.includes("provision");   // remplissage : réinitialise et rejoue
        let rps = [];
        if (canSnap) { try { rps = (await CTX.api("switches/" + curId + "/snapshots")).restore_points || []; } catch (e) { /* aucun */ } }
        // Où vit l'exemplaire, dit à l'écran : un backup natif est SUR l'équipement, et une remise
        // à zéro l'y efface. Tant que l'outil ne l'affichait pas, une sauvegarde disparue restait
        // listée comme valide et ne se révélait qu'au moment du rappel.
        const rows = list.map((x) => {
            const perdu = (x.on_device === false);
            const lieu = perdu
                ? ' <span class="dash-pill down" title="Une remise à zéro efface les fichiers de l\'équipement">absent de l\'équipement</span>'
                : (x.in_tool ? ' <span class="dash-pill up" title="Copie conservée hors équipement">dans l\'outil</span>' : "");
            return "<tr><td><strong>" + esc(x.label) + "</strong>" + (x.is_default ? ' <span class="dash-pill accent">DÉFAUT</span>' : "") + lieu +
            (x.note ? '<br><span class="muted">' + esc(x.note) + "</span>" : "") +
            (x.partial ? '<br><span class="muted">partielle — ' + esc(x.partial) + "</span>" : "") + "</td>" +
            '<td class="muted">' + esc((x.created_at || "").replace("T", " ")) + (x.size ? " · " + Math.round(x.size / 1024) + " Ko" : "") + "</td>" +
            "<td>" + (perdu ? "" : '<button class="btn btn-orange cfg-restore" data-id="' + x.id + '" data-label="' + esc(x.label) + '">↩ Rappeler</button> ') +
            (x.in_tool ? '<button class="btn cfg-text" data-id="' + x.id + '" data-label="' + esc(x.label) + '">Texte</button> ' : "") +
            (x.in_tool && canFill ? '<button class="btn btn-red cfg-fill" data-id="' + x.id + '" data-label="' + esc(x.label) + '">Remplir…</button> ' : "") +
            (x.is_default ? "" : '<button class="btn cfg-default" data-id="' + x.id + '">Marquer défaut</button> ') +
            '<button class="btn btn-red cfg-del" data-id="' + x.id + '">Suppr.</button></td></tr>';
        }).join("");
        const prows = profs.map((p) =>
            "<tr><td><strong>" + esc(p.name) + "</strong>" + (p.from_switch ? ' <span class="muted">· depuis ' + esc(p.from_switch) + "</span>" : "") + "</td>" +
            '<td class="muted">' + esc((p.created_at || "").replace("T", " ")) + "</td>" +
            '<td><button class="btn prof-view" data-id="' + p.id + '">Voir</button> ' +
            '<button class="btn btn-blue prof-diff" data-id="' + p.id + '" data-name="' + esc(p.name) + '">Comparer à l\'actif</button> ' +
            (canFill ? '<button class="btn btn-red prof-fill" data-id="' + p.id + '" data-name="' + esc(p.name) + '">Remplir…</button> ' : "") +
            '<button class="btn btn-red prof-del" data-id="' + p.id + '">Suppr.</button></td></tr>'
        ).join("");
        const rprows = rps.map((r) =>
            '<tr><td class="muted">' + esc((r.created_at || "").replace("T", " ")) + "</td>" +
            "<td>" + esc(r.reason || "—") + ' <span class="dash-pill ' + (r.auto ? "accent" : "unk") + '">' + (r.auto ? "auto" : "manuel") + "</span></td>" +
            '<td><button class="btn btn-orange rp-restore" data-id="' + r.id + '" data-when="' + esc((r.created_at || "").replace("T", " ")) + '">↩ Restaurer</button> ' +
            '<button class="btn btn-red rp-del" data-id="' + r.id + '">Suppr.</button></td></tr>'
        ).join("");
        // Le rappel dépend d'une CAPACITÉ du pilote, plus du vendeur : cette copie annonçait
        // encore « aucune commande n'est envoyée » sur RouterOS, où l'application est branchée.
        const canApplyL2 = capsList.includes("l2_apply");
        const profSub = canApplyL2 ? "portables · applicables sur ce switch" : "portables · lecture seule (préparation)";
        const profBanner = "Un profil capture la config L2 (VLAN, ports) en <b>commandes portables</b>, indépendantes de l'équipement. « Comparer à l'actif » liste les différences"
            + (canApplyL2 ? " — que tu peux ensuite <b>appliquer</b> (rappel d'état) depuis la comparaison."
                          : " ; <b>aucune commande n'est envoyée</b> sur ce vendeur (préparation).");
        // La LISTE des plans a quitté cet onglet : plus besoin de l'aller chercher. On garde
        // seulement de quoi savoir s'il faut mentionner la bibliothèque à ce transport.
        const canPlan = capsList.includes("port_vlans");
        // Deux groupes, nommés par le GESTE et non par l'objet : « comparer » d'un côté,
        // « revenir en arrière » de l'autre. C'est la question que se pose l'exploitant en
        // ouvrant cet onglet — pas « qu'est-ce qu'un profil ».
        c.innerHTML =
            '<div class="sw-group-head"><h3>Mettre en service</h3>' +
              "<span>un switch neuf : adresse, VLAN, ports — dans cet ordre</span></div>" +
            '<section class="sw-section">' +
              '<div class="nbx-banner">Les trois étapes à la suite, en un seul geste. ' +
              "L'ordre compte : l'adresse coupe la liaison, et un plan de ports <b>pose</b> les " +
              "ports dans des VLAN qu'il ne <b>crée</b> pas. Chaque étape est facultative.</div>" +
              '<div class="sw-actions"><button class="btn btn-blue com-open" type="button">Mettre en service…</button>' +
              (canFill ? '<button class="btn btn-red cfg-base" type="button">Repartir de zéro…</button>' : "") + "</div>" +
              (canFill ? '<div class="muted">« Repartir de zéro » est la variante brutale du même geste : elle ' +
                "<b>réinitialise</b> l'équipement et rejoue une configuration au redémarrage, au lieu d'écrire " +
                "par-dessus l'existant. À réserver à un switch neuf, ou qu'on veut ramener d'un coup à un état " +
                "connu.</div>" : "") +
            "</section>" +
            '<div class="sw-group-head"><h3>Comparer</h3>' +
              "<span>où en est ce switch par rapport à ce qu'on attend</span></div>" +
            '<section class="sw-section">' +
              '<div class="sw-section-head"><h4>Profils de config</h4><span class="sw-section-sub">' + profSub + "</span></div>" +
              '<div class="sw-actions"><button class="btn btn-green prof-capture" type="button">Capturer la config L2</button></div>' +
              '<div class="nbx-banner">' + profBanner + "</div>" +
              (prows ? '<table class="sw-tbl"><thead><tr><th>Profil</th><th>Capturé</th><th></th></tr></thead><tbody>' + prows + "</tbody></table>"
                     : '<div class="sw-empty"><b>Aucun profil pour ce switch.</b><br>Un profil fige la config L2 ' +
                       "(VLAN, ports) à un instant donné, pour <b>comparer</b> plus tard : « où en est ce switch " +
                       "par rapport à ce qu'on attend ? ». À capturer quand la configuration est jugée bonne — " +
                       "c'est elle qui servira de référence.</div>") +
            "</section>" +
            '<div class="sw-group-head"><h3>Revenir en arrière</h3>' +
              "<span>deux filets, qui ne coûtent pas la même chose</span></div>" +
            (canSnap ?
            '<section class="sw-section">' +
              '<div class="sw-section-head"><h4>Points de restauration</h4><span class="sw-section-sub">rollback L2 · sans redémarrage</span></div>' +
              '<div class="sw-actions"><button class="btn btn-green rp-snap" type="button">Snapshot maintenant</button></div>' +
              '<div class="nbx-banner">Capture l\'état L2 (VLAN, ports) ; « Restaurer » le réinjecte <b>sans reboot</b> (contrairement aux sauvegardes). Un point est créé <b>automatiquement avant chaque application de profil</b>. Les ' + 12 + ' derniers sont conservés.</div>' +
              (rprows ? '<table class="sw-tbl"><thead><tr><th>Créé</th><th>Raison</th><th></th></tr></thead><tbody>' + rprows + "</tbody></table>"
                      : '<div class="sw-empty"><b>Aucun point de restauration.</b><br>Un point capture l\'état L2 et se ' +
                        "rejoue <b>sans redémarrer</b> l'équipement — c'est le filet le moins coûteux. " +
                        "L'outil en crée un <b>automatiquement avant chaque écriture en masse</b> : il y en aura " +
                        "donc dès la première application de profil ou de plan.</div>") +
            "</section>" : "") +
            '<section class="sw-section">' +
              '<div class="sw-section-head"><h4>Sauvegardes</h4><span class="sw-section-sub">backup binaire · lié à ce switch</span></div>' +
              '<div class="sw-actions"><button class="btn btn-green cfg-save" type="button">Sauvegarder la config courante</button>' +
              (def ? '<button class="btn btn-orange cfg-restore-def" type="button">↩ Remettre la config par défaut</button>'
                   : "") + "</div>" +
              (!def && rows ? '<div class="muted">Aucune sauvegarde n\'est marquée « défaut ». ' +
                "Marquez-en une ci-dessous : elle deviendra l'état auquel ce switch revient d'un seul geste, " +
                "sans avoir à choisir dans la liste.</div>" : "") +
              '<div class="nbx-banner warn">Restaurables <b>uniquement sur ce switch</b>. ⚠ « Rappeler » <b>redémarre l\'équipement</b> (coupure brève).</div>' +
              (rows ? '<table class="sw-tbl"><thead><tr><th>Config</th><th>Enregistrée</th><th></th></tr></thead><tbody>' + rows + "</tbody></table>"
                    : '<div class="sw-empty"><b>Aucune sauvegarde.</b><br>Une sauvegarde fige <b>toute</b> la ' +
                    "configuration, pas seulement le L2 — mais son rappel <b>redémarre l'équipement</b>. " +
                    "À prendre avant une intervention lourde, ou juste après une mise en service réussie, " +
                    "pour avoir un état de référence auquel revenir.</div>") +
            "</section>" +
            // Le plan de ports a quitté cet onglet : il décrit un USAGE et se transporte, donc
            // il appartient à la bibliothèque. Le dire ici évite qu'on le cherche.
            (canPlan ? '<div class="muted" style="margin-top:14px">Les <b>plans de ports</b> s\'appliquent ' +
              "depuis « Mettre en service » ci-dessus. Pour en <b>écrire</b> un, ou capturer celui de ce " +
              "switch : " +
              '<button class="btn btn-sm plan-goto" type="button">Bibliothèque → Plans de ports</button></div>' : "");
        c.querySelector(".cfg-save").onclick = saveConfig;
        const cbb = c.querySelector(".cfg-base");
        if (cbb) cbb.onclick = () => fillScreen("base", null, "la base générée");
        const drb = c.querySelector(".cfg-restore-def");
        if (drb) drb.onclick = () => restoreConfig(def.id, def.label + " (défaut)");
        c.querySelectorAll(".cfg-restore").forEach((b) => b.onclick = () => restoreConfig(b.dataset.id, b.dataset.label));
        c.querySelectorAll(".cfg-default").forEach((b) => b.onclick = () => setDefaultConfig(b.dataset.id));
        c.querySelectorAll(".cfg-del").forEach((b) => b.onclick = () => delConfig(b.dataset.id));
        c.querySelectorAll(".cfg-text").forEach((b) => b.onclick = () => viewConfigText(b.dataset.id, b.dataset.label));
        c.querySelectorAll(".cfg-fill").forEach((b) => b.onclick = () => fillScreen("config", b.dataset.id, b.dataset.label));
        c.querySelectorAll(".prof-fill").forEach((b) => b.onclick = () => fillScreen("profile", b.dataset.id, b.dataset.name));
        c.querySelector(".prof-capture").onclick = captureProfile;
        c.querySelectorAll(".prof-view").forEach((b) => b.onclick = () => viewProfile(b.dataset.id));
        c.querySelectorAll(".prof-diff").forEach((b) => b.onclick = () => diffProfile(b.dataset.id, b.dataset.name));
        c.querySelectorAll(".prof-del").forEach((b) => b.onclick = () => delProfile(b.dataset.id));
        const pgo = c.querySelector(".plan-goto"); if (pgo) pgo.onclick = showPortPlans;
        const cob = c.querySelector(".com-open"); if (cob) cob.onclick = showCommissioning;
        const snb = c.querySelector(".rp-snap"); if (snb) snb.onclick = createSnapshot;
        c.querySelectorAll(".rp-restore").forEach((b) => b.onclick = () => restoreSnapshot(b.dataset.id, b.dataset.when));
        c.querySelectorAll(".rp-del").forEach((b) => b.onclick = () => delSnapshot(b.dataset.id));
    }
    async function saveConfig() {
        const label = await uiPrompt({ title: "Sauvegarder la config", label: "Nom de cette config", placeholder: "ex. « Défaut », « Concert X »" });
        if (label === null) return;
        const c = $("#sw-content"); CTX.toast("Sauvegarde en cours…", "info");
        try { await CTX.api("switches/" + curId + "/configs", { body: { label: (label || "").trim() || "config" } }); CTX.toast("Config sauvegardée.", "info"); renderConfigs(); }
        catch (e) { CTX.toast(e.message, "error"); }
    }
    async function restoreConfig(cid, label) {
        const swos = (vendor === "mikrotik_swos");
        const msg = swos
            ? "Rappeler la config « " + label + " » ?\n\nLa config VLAN / ports sera appliquée immédiatement, SANS redémarrage. Un point de restauration automatique est créé avant."
            : "Rappeler la config « " + label + " » ?\n\n⚠ L'ÉQUIPEMENT VA REDÉMARRER (coupure brève).\nLa config courante non sauvegardée sera perdue.";
        if (!confirm(msg)) return;
        try {
            const r = await CTX.api("switches/" + curId + "/configs/" + cid + "/restore", { body: {} });
            CTX.toast(swos
                ? "Config rappelée" + (r.restored && r.restored.length ? " (" + r.restored.join(", ") + ")" : "") + " — sans redémarrage."
                : "Restauration lancée — l'équipement redémarre.", "info");
        } catch (e) { CTX.toast(e.message, "error"); }
    }
    async function setDefaultConfig(cid) {
        try { await CTX.api("switches/" + curId + "/configs/" + cid + "/default", { body: {} }); renderConfigs(); }
        catch (e) { CTX.toast(e.message, "error"); }
    }
    async function delConfig(cid) {
        if (!confirm("Supprimer cette config enregistrée ?")) return;
        try { await CTX.api("switches/" + curId + "/configs/" + cid, { method: "DELETE" }); renderConfigs(); }
        catch (e) { CTX.toast(e.message, "error"); }
    }
    // ── Profils de config L2 « par commandes » ──
    async function captureProfile() {
        const name = await uiPrompt({ title: "Capturer la config L2", label: "Nom du profil", placeholder: "ex. « état régie », « concert X »", okLabel: "Capturer" });
        if (name === null) return;
        CTX.toast("Capture en cours…", "info");
        try { await CTX.api("switches/" + curId + "/config-profile/capture", { body: { name: (name || "").trim() } }); CTX.toast("Profil capturé.", "info"); renderConfigs(); }
        catch (e) { CTX.toast(e.message, "error"); }
    }
    async function planEditor(pid) {
        // L'éditeur travaille en POSITIONS et en plages, comme le catalogue de modèles : c'est la
        // même convention que la numérotation SW-P-08, et il vaut mieux une convention réutilisée
        // qu'une deuxième à faire vivre. La dernière plage qui couvre une position l'emporte —
        // « 1–28 en accès 10 », puis « 24 en trunk », se lit dans cet ordre.
        const c = $("#sw-content");
        let pl = { name: "", note: "", roles: [] };
        if (pid) { try { pl = await CTX.api("port-plans/" + pid); } catch (e) { CTX.toast(e.message, "error"); return; } }
        const ligne = (r) => {
            r = r || { first: 1, last: 1, role: "access", vlan: 1, vlans: [], native: "" };
            const trunk = r.role === "trunk";
            return '<tr class="plan-row">' +
                '<td><input class="pr-first" type="number" min="1" max="999" style="width:5em" value="' + (r.first || 1) + '"></td>' +
                '<td><input class="pr-last" type="number" min="1" max="999" style="width:5em" value="' + (r.last || 1) + '"></td>' +
                '<td><select class="pr-role">' +
                    '<option value="patch"' + (r.role === "patch" || r.role === "access" ? " selected" : "") + ">patch</option>" +
                    '<option value="machine"' + (r.role === "machine" ? " selected" : "") + ">machine</option>" +
                    '<option value="admin"' + (r.role === "admin" ? " selected" : "") + ">admin</option>" +
                    '<option value="trunk"' + (trunk && !r.all ? " selected" : "") + ">trunk (liste)</option>" +
                    '<option value="trunk-all"' + (trunk && r.all ? " selected" : "") + ">trunk (tout)</option></select></td>" +
                '<td><input class="pr-vlans" style="width:12em" placeholder="10 · 10,99 · (tout : VLAN exclus)" value="' +
                    esc(trunk ? (r.all ? (r["except"] || []).join(",") : (r.vlans || []).join(","))
                              : String(r.vlan == null ? "" : r.vlan)) + '"></td>' +
                '<td><input class="pr-native" type="number" min="1" max="4094" style="width:6em" placeholder="natif" value="' +
                    esc(r.native == null ? "" : String(r.native)) + '"></td>' +
                '<td><button class="btn btn-red pr-del" type="button">✕</button></td></tr>';
        };
        c.innerHTML =
            '<div class="mdl-head"><button class="btn plan-back" type="button">← Configs</button>' +
            '<h3 style="margin:0">' + (pid ? "Modifier le plan" : "Nouveau plan de ports") + "</h3></div>" +
            '<section class="sw-section"><div class="sw-detail-card" style="max-width:760px">' +
            '<label for="plan-name">Nom de l\'usage</label>' +
            '<input id="plan-name" value="' + esc(pl.name || "") + '" placeholder="Pélicase BridgeM Tx">' +
            '<label for="plan-note">Note</label><input id="plan-note" value="' + esc(pl.note || "") + '">' +
            "</div></section>" +
            '<section class="sw-section"><div class="sw-section-head"><h4>Rôles par position</h4>' +
            '<span class="sw-section-sub">la dernière plage qui couvre une position l\'emporte · « natif » ne concerne qu\'un trunk</span></div>' +
            '<table class="sw-tbl"><thead><tr><th>De</th><th>À</th><th>Rôle</th><th>VLAN</th><th>Natif</th><th></th></tr></thead>' +
            '<tbody id="plan-rows">' + ((pl.roles || []).map(ligne).join("") || ligne(null)) + "</tbody></table>" +
            '<div class="sw-actions"><button class="btn plan-add" type="button">＋ Plage</button>' +
            '<button class="btn btn-green plan-save" type="button">Enregistrer</button></div></section>';
        c.querySelector(".plan-back").onclick = showPortPlans;
        const brancher = () => c.querySelectorAll(".pr-del").forEach((b) => b.onclick = () => {
            const corps = $("#plan-rows");
            if (corps.querySelectorAll(".plan-row").length > 1) b.closest("tr").remove();
            else CTX.toast("Un plan sans rôle ne décrit rien.", "error");
        });
        brancher();
        c.querySelector(".plan-add").onclick = () => {
            $("#plan-rows").insertAdjacentHTML("beforeend", ligne(null)); brancher();
        };
        c.querySelector(".plan-save").onclick = async () => {
            const roles = Array.from(c.querySelectorAll(".plan-row")).map((tr) => {
                const role = tr.querySelector(".pr-role").value;
                const vl = tr.querySelector(".pr-vlans").value.split(",").map((x) => x.trim()).filter(Boolean);
                const nat = tr.querySelector(".pr-native").value.trim();
                const base = { first: +tr.querySelector(".pr-first").value, last: +tr.querySelector(".pr-last").value,
                               role: role === "trunk-all" ? "trunk" : role };
                // « trunk (tout) » : le champ VLAN sert alors à lister ce qu'on EXCLUT — un
                // parking isolé n'a de sens que s'il ne monte sur aucun uplink.
                if (role === "trunk-all") { base.all = true; base["except"] = vl.map(Number); }
                else if (role === "trunk") { base.vlans = vl.map(Number); if (nat) base.native = +nat; }
                else base.vlan = vl.length ? +vl[0] : null;
                return base;
            });
            const body = { name: $("#plan-name").value.trim(), note: $("#plan-note").value.trim(), roles: roles };
            if (pid) body.id = pid;
            try { await CTX.api("port-plans", { body: body }); CTX.toast("Plan enregistré.", "info"); showPortPlans(); }
            catch (e) { CTX.toast(e.message, "error"); }
        };
    }
    async function fillScreen(kind, id, label) {
        // Le remplissage EFFACE l'équipement et le redémarre. L'écran est donc construit dans
        // l'ordre où l'on décide : d'abord l'accès qu'on va poser, ensuite le script EXACT qui
        // sera rejoué, et seulement après le bouton. Personne n'efface un switch sans avoir pu
        // lire ce qui le remplacera.
        const c = $("#sw-content");
        c.innerHTML = '<div class="meta">Lecture du chemin d\'administration…</div>';
        let mg = {};
        try { mg = (await CTX.api("switches/" + curId + "/mgmt")).mgmt || {}; } catch (e) { /* switch vierge */ }
        // La BASE n'est pas un fichier : elle se fabrique depuis la disposition réelle de
        // l'équipement. Les défauts viennent donc de ce qu'on vient de lire — trunk sur la
        // dernière position, admin sur l'avant-dernière — et non d'un gabarit figé qui ne
        // vaudrait que pour un modèle.
        const base = (kind === "base");
        let nbp = 0;
        if (base) { try { nbp = ((await CTX.api("switches/" + curId + "/ports")).ports || []).length; } catch (e) { /* hors ligne */ } }
        const blocBase = base
            ? '<section class="sw-section"><div class="sw-section-head"><h4>Disposition</h4>' +
              '<span class="sw-section-sub">' + (nbp ? nbp + " ports lus sur l\'équipement" : "équipement non lu") +
              " · positions, pas noms d\'interface</span></div>" +
              '<div class="sw-detail-card" style="max-width:640px">' +
              '<label for="base-trunk">Position du trunk</label>' +
              '<input id="base-trunk" type="number" min="1" value="' + (nbp || "") + '">' +
              '<label for="base-admin">Position du port d\'administration <span class="muted">(vide = aucun)</span></label>' +
              '<input id="base-admin" type="number" min="1" value="' + (nbp > 1 ? nbp - 1 : "") + '">' +
              '<label for="base-park">VLAN de parking</label><input id="base-park" type="number" value="666">' +
              '<label for="base-vmgmt">VLAN d\'administration</label><input id="base-vmgmt" type="number" value="99">' +
              "</div></section>"
            : "";
        c.innerHTML =
            '<div class="mdl-head"><button class="btn fill-back" type="button">← Configs</button>' +
            '<h3 style="margin:0">Remplir depuis « ' + esc(label || "") + ' »</h3></div>' +
            '<div class="nbx-banner"><b>Ce geste efface la configuration de l\'équipement et le ' +
            'redémarre</b> (environ 90 s). Il repart d\'un switch vide et rejoue le script au ' +
            'démarrage — c\'est ce qui évite les restes de l\'ancienne configuration. Une ' +
            'sauvegarde texte est prise avant, et conservée dans l\'outil.</div>' +
            '<section class="sw-section"><div class="sw-section-head"><h4>Accès de la cible</h4>' +
            '<span class="sw-section-sub">posé en TÊTE du script : si le reste échoue, l\'équipement ' +
            'répond encore et sait dire pourquoi. Ces valeurs sont celles de CE switch, jamais ' +
            'héritées de la source.</span></div>' +
            '<div class="sw-detail-card" style="max-width:640px">' +
            '<label for="fill-addr">Adresse d\'administration</label>' +
            '<input id="fill-addr" value="' + esc(mg.address || "") + '" placeholder="192.0.2.86/24">' +
            '<label for="fill-if">Interface</label>' +
            '<input id="fill-if" value="' + esc(mg.interface || "") + '" placeholder="ether2">' +
            '<label for="fill-gw">Passerelle par défaut</label>' +
            '<input id="fill-gw" value="' + esc(mg.gateway || "") + '" placeholder="192.0.2.254">' +
            '</div></section>' + blocBase +
            '<div class="sw-actions"><button class="btn fill-preview" type="button">Aperçu du script</button></div>' +
            '<div id="fill-out"></div>';
        c.querySelector(".fill-back").onclick = renderConfigs;
        const lire = () => ({ source: base
                                ? { kind: "base",
                                    trunk: +$("#base-trunk").value || null,
                                    admin: +$("#base-admin").value || null,
                                    parking: +$("#base-park").value || 666,
                                    mgmt_vlan: +$("#base-vmgmt").value || 99 }
                                : { kind: kind, id: id },
                              mgmt: { address: $("#fill-addr").value.trim(),
                                      interface: $("#fill-if").value.trim(),
                                      gateway: $("#fill-gw").value.trim() } });
        c.querySelector(".fill-preview").onclick = async () => {
            const out = $("#fill-out");
            out.innerHTML = '<div class="meta">Construction du script…</div>';
            let d;
            try { d = await CTX.api("switches/" + curId + "/provision/preview", { body: lire() }); }
            catch (e) { out.innerHTML = '<div class="sw-msg-error">' + esc(e.message) + "</div>"; return; }
            out.innerHTML =
                '<section class="sw-section"><div class="sw-section-head"><h4>Script rejoué au démarrage</h4>' +
                '<span class="sw-section-sub">' + d.lines + " lignes · " + Math.round(d.size / 1024) +
                " Ko · source : " + esc(d.source) + "</span></div>" +
                (d.self_carrying
                    ? '<div class="nbx-banner">Script <b>autoporteur</b> : il crée lui-même ' +
                      "l'interface qui portera son adresse, donc son ORDRE est sa sûreté. Aucun " +
                      "préambule n'est ajouté et rien n'est retiré — seules l'adresse, la " +
                      "passerelle et l'identité sont réécrites pour cet équipement.</div>"
                    : "") +
                ((d.substituted || []).length
                    ? '<div class="muted" style="margin-bottom:6px">Réécrit pour ce switch :<br><code>' +
                      (d.substituted || []).map(esc).join("</code><br><code>") + "</code></div>"
                    : "") +
                ((d.dropped || []).length
                    ? '<div class="muted" style="margin-bottom:6px">Retiré du corps, car déjà posé par ' +
                      "l'accès (un doublon arrêterait l'import) :<br><code>" +
                      (d.dropped || []).map(esc).join("</code><br><code>") + "</code></div>"
                    : "") +
                reAdressage(d.retarget) +
                accesApres(d.access) +
                '<pre class="sw-cfg">' + esc(d.script || "") + "</pre>" +
                '<div class="sw-actions"><button class="btn btn-red fill-go" type="button">' +
                "⚠ Effacer et remplir…</button></div></section>";
            out.querySelector(".fill-go").onclick = () => runFill(lire(), label, d.access);
        };
    }
    // Après une base, les ports d'accès tombent dans le parking, dont le bridge n'est PAS
    // membre : rien n'y répond, pas même le Winbox par MAC. Le dire AVANT d'effacer, parce que
    // le découvrir après coûte un déplacement — et se lit à tort comme un remplissage raté.
    // Poser une AUTRE adresse que celle de la fiche est le cas normal d'un réadressage, pas une
    // faute : l'outil réécrit la fiche dès que le script est parti. Ce qu'il faut, c'est le DIRE
    // — l'écran l'a longtemps refusé à l'aperçu tout en l'acceptant à l'application.
    function reAdressage(r) {
        if (!r || !r.to) return "";
        return '<div class="nbx-banner"><b>Réadressage.</b> Ce remplissage pose <code>' +
               esc(r.to) + "</code> alors que la fiche porte <code>" + esc(r.from || "—") +
               "</code>. L'inventaire sera mis à jour tout seul dès que le script sera parti ; " +
               "l'équipement ne répondra qu'une fois joignable à sa nouvelle adresse.</div>";
    }

    function accesApres(a) {
        if (!a) return "";
        const par = [];
        if (a.admin) par.push("le port <b>" + esc(String(a.admin_pos)) + "</b> (" + esc(a.admin) +
                              ", Admin) — depuis une machine du même sous-réseau que " +
                              esc(String(a.address || "l'adresse posée")));
        par.push("le port <b>" + esc(String(a.trunk_pos)) + "</b> (" + esc(a.trunk) +
                 ", Trunk) — VLAN " + esc(String(a.mgmt_vlan)) + " tagué");
        return '<div class="nbx-banner"><b>Après le remplissage, l\'équipement ne répondra que par ' +
               "</b>" + par.join(" <b>ou</b> ") + ". Les " + a.isoles.length +
               " autres port(s) (" + esc(a.isoles.join(", ")) + ") partent au parking " +
               esc(String(a.parking)) + ", isolé : ni adresse ni Winbox par MAC n'y répondent. " +
               "<b>Rebranchez-vous avant d'effacer.</b></div>";
    }

    function resumeAcces(a) {
        if (!a) return "";
        return "\n\nAprès redémarrage, seuls le port " + a.trunk_pos + " (Trunk" +
               (a.admin ? ") et le port " + a.admin_pos + " (Admin" : "") +
               ") donneront accès. Les autres seront isolés au parking " + a.parking + ".";
    }

    async function runFill(body, label, acces) {
        if (!confirm("Effacer la configuration de ce switch et la remplacer depuis « " + label +
                     " » ?\nL'équipement redémarre — environ 90 secondes sans réponse.\n\n" +
                     "Adresse posée : " + (body.mgmt || {}).address +
                     "\nSi elle diffère de l'adresse actuelle, l'inventaire sera mis à jour et " +
                     "le switch ne répondra qu'une fois rebrassé au bon endroit." +
                     resumeAcces(acces))) return;
        const out = $("#fill-out");
        out.innerHTML = '<div class="meta">Sauvegarde, puis réinitialisation…</div>';
        let r;
        try { r = await CTX.api("switches/" + curId + "/provision", { body: Object.assign({ confirm: true, retarget: true }, body) }); }
        catch (e) { out.innerHTML = '<div class="sw-msg-error">' + esc(e.message) + "</div>"; return; }
        const filet = r.backup
            ? "Sauvegarde « " + esc(r.backup.label) + " » conservée dans l'outil (" + Math.round(r.backup.size / 1024) + " Ko)."
            : '<b>Sans filet</b> — la sauvegarde a échoué : ' + esc(r.backup_error || "raison inconnue");
        out.innerHTML = '<div class="nbx-banner">' + filet + "</div>" + accesApres(acces) +
                        '<div class="meta" id="fill-wait">Réinitialisation lancée. Attente du retour de l\'équipement…</div>';
        // On sonde le switch plutôt que d'annoncer un succès : le seul fait qui compte est qu'il
        // réponde à nouveau, et c'est mesurable.
        const t0 = Date.now();
        for (let i = 0; i < 40; i++) {
            await new Promise((r2) => setTimeout(r2, 5000));
            const s = Math.round((Date.now() - t0) / 1000);
            try {
                const t = await CTX.api("switches/" + curId + "/test", { body: {} });
                if (t && t.ok) {
                    const ok = $("#fill-wait");
                    if (ok) ok.innerHTML = '<span class="dash-pill up">revenu après ' + s + " s</span> " + esc(t.info || "");
                    CTX.toast("Remplissage terminé, l'équipement répond.", "info");
                    return;
                }
            } catch (e) { /* attendu pendant le redémarrage */ }
            const w = $("#fill-wait"); if (w) w.textContent = "Attente du retour de l'équipement… " + s + " s";
        }
        // Ce qu'on a mesuré, c'est que LE SERVEUR ne le voit pas — pas que le remplissage a
        // échoué. Les deux se ressemblent à l'écran et ne se corrigent pas pareil : annoncer un
        // échec envoie chercher un bug là où il n'y a qu'un câble.
        const ko = $("#fill-wait");
        if (ko) ko.innerHTML = '<span class="dash-pill down">Bobi.Tools ne le voit pas après 200 s' +
            "</span> — le script est parti et l'équipement a redémarré ; ce test-ci est lancé " +
            "<b>depuis le serveur</b>, pas depuis votre poste. Si l'équipement est sur un banc ou " +
            "sur un autre réseau que " + esc(((body.mgmt || {}).address || "").split("/")[0]) +
            ", c'est attendu : rebranchez-le, ou vérifiez-le sur place par " +
            (acces ? "le port " + acces.trunk_pos + " (Trunk)" +
                     (acces.admin ? " ou le port " + acces.admin_pos + " (Admin)" : "")
                   : "son port d'administration") +
            ". L'export texte d'avant remplissage reste dans l'onglet Configs.";
    }
    async function viewConfigText(cid, label) {
        // L'exemplaire qui survit à une remise à zéro n'a de valeur que si on peut le SORTIR de
        // l'outil — au moment où l'équipement, lui, ne répond plus.
        const c = $("#sw-content");
        let d;
        try { d = await CTX.api("switches/" + curId + "/configs/" + cid + "/text"); }
        catch (e) { CTX.toast(e.message, "error"); return; }
        c.innerHTML =
            '<div class="mdl-head"><button class="btn cfg-back" type="button">← Configs</button>' +
            '<h3 style="margin:0">Sauvegarde : ' + esc(label || d.label || "") + "</h3></div>" +
            '<div class="muted" style="margin-bottom:6px">' + esc((d.created_at || "").replace("T", " ")) +
            " · " + Math.round((d.size || 0) / 1024) + " Ko · conservé dans l'outil, hors équipement</div>" +
            '<div class="sw-actions"><button class="btn cfg-copy" type="button">Copier</button></div>' +
            '<pre class="sw-cfg">' + esc(d.text || "") + "</pre>";
        c.querySelector(".cfg-back").onclick = renderConfigs;
        c.querySelector(".cfg-copy").onclick = () => {
            navigator.clipboard.writeText(d.text || "").then(
                () => CTX.toast("Export copié.", "info"),
                () => CTX.toast("Copie refusée par le navigateur.", "error"));
        };
    }
    async function viewProfile(pid) {
        const c = $("#sw-content");
        let p;
        try { p = await CTX.api("config-profiles/" + pid); }
        catch (e) { CTX.toast(e.message, "error"); return; }
        c.innerHTML =
            '<div class="mdl-head"><button class="btn prof-back" type="button">← Configs</button>' +
            '<h3 style="margin:0">Profil : ' + esc(p.name) + "</h3></div>" +
            '<div class="muted" style="margin-bottom:6px">' + esc(vlabel(p.vendor)) + (p.from_switch ? " · depuis " + esc(p.from_switch) : "") + "</div>" +
            '<pre class="sw-cfg">' + esc(p.script || "") + "</pre>";
        c.querySelector(".prof-back").onclick = renderConfigs;
        const vg = c.querySelector(".plan-vers-gabarits");
        if (vg) vg.onclick = () => { setActiveTool("sw-templates"); showTemplates(); };
    }
    // Un plan de ports et un profil produisent le MÊME contrat d'actions (op/k/key/label/
    // command/detail/risk) : ils partagent donc le même écran. Deux rendus divergeraient au
    // premier correctif, et un opérateur qui lit deux tableaux différents pour le même geste
    // finit par se tromper sur l'un des deux.
    const DIFF_BASE = { profile: "config-profile", plan: "port-plan" };
    async function diffProfile(pid, name, kind) {
        kind = kind || "profile";
        const base = "switches/" + curId + "/" + DIFF_BASE[kind] + "/" + pid;
        const c = $("#sw-content");
        c.innerHTML = '<div class="meta">Comparaison à l\'actif (lecture seule)…</div>';
        let d;
        try { d = await CTX.api(base + "/diff", { body: {} }); }
        catch (e) { c.innerHTML = '<div class="mdl-head"><button class="btn prof-back" type="button">← Configs</button></div><div class="sw-msg-error">' + esc(e.message) + "</div>"; c.querySelector(".prof-back").onclick = renderConfigs; return; }
        const OP = { add: ["à créer", "up"], set: ["à modifier", "warn"], remove: ["en trop", "down"] };
        const canApply = !!d.can_apply;          // capacité du pilote, pas une liste de vendeurs
        // Une action risquée — identité, adressage, suppression — n'est PAS pré-cochée. Un profil
        // est le clone d'un équipement : son adresse de management y est, et deux switchs à la
        // même adresse, c'est deux switchs perdus. Elle s'applique parce qu'on l'a lue.
        const rows = (d.actions || []).map((a) => {
            const o = OP[a.op] || [a.op, "unk"];
            const chk = (canApply && a.key)
                ? '<input type="checkbox" class="prof-appr" value="' + esc(a.key) + '"' + (a.risk ? "" : " checked") + ">"
                : "";
            const mark = (a.risk ? ' <span class="dash-pill down" title="Non cochée par défaut">' + esc(a.risk) + "</span>" : "")
                + (a.notable ? ' <span class="dash-pill warn" title="Ce port n\'aurait pas dû changer">' + esc(a.notable) + "</span>" : "");
            return "<tr><td>" + chk + '</td><td><span class="dash-pill ' + o[1] + '">' + o[0] + "</span></td><td>" + esc(a.kind) + mark +
                "</td><td><code>" + esc(a.command || a.label) + "</code>" + (a.detail ? '<br><span class="muted">' + esc(a.detail) + "</span>" : "") + "</td></tr>";
        }).join("");
        const sm = d.summary || {};
        const applyBtn = (canApply && rows)
            ? '<button class="btn btn-orange prof-apply" type="button">↩ Appliquer la sélection…</button> '
            + '<button class="btn prof-appr-toggle" type="button">Tout (dé)cocher</button>' : "";
        c.innerHTML =
            '<div class="mdl-head"><button class="btn prof-back" type="button">← Configs</button>' +
            '<h3 style="margin:0">Diff « ' + esc(name) + " » → " + esc(d.switch || "") + "</h3></div>" +
            // Les positions qu'un plan demande et que l'équipement n'a pas : on AVERTIT, on ne
            // bloque pas — le reste du plan reste applicable, et l'écran doit dire pourquoi
            // certaines lignes manquent plutôt que de les taire.
            (d.vlan_filtering === false
                ? '<div class="nbx-banner warn">Le bridge de ce switch <b>ne filtre pas les VLAN</b> : ' +
                  "le plan sera écrit mais restera <b>sans effet</b> tant que <code>vlan-filtering</code> " +
                  "n'est pas activé. L'outil ne l'active pas lui-même — sur un équipement en service, " +
                  "basculer le filtrage coupe le trafic qui n'a pas encore été déclaré.</div>"
                : "") +
            ((d.missing_positions || []).length
                ? '<div class="nbx-banner">Positions demandées par le plan et absentes de cet ' +
                  "équipement (" + d.ports + " ports) : <b>" + (d.missing_positions || []).join(", ") +
                  "</b>. Le reste du plan s'applique."
                  + "</div>"
                : "") +
            // VLAN MANQUANTS : bloquant, et il faut le dire avant que l'opérateur ne clique.
            // Un plan POSE les ports dans des VLAN, il ne les crée pas — sans eux, les ports
            // seraient écrits dans le vide et rien ne commuterait, sans le moindre symptôme.
            ((d.missing_vlans || []).length
                ? '<div class="nbx-banner warn">VLAN exigés par ce plan et <b>absents de ce ' +
                  "switch</b> : <b>" + (d.missing_vlans || []).join(", ") + "</b>. " +
                  "Un plan de ports <b>pose</b> les ports dans des VLAN, il ne les <b>crée</b> pas — " +
                  "c'est le rôle d'un <b>gabarit VLAN</b>. Appliquez-en un d'abord, sinon " +
                  "l'application sera refusée : des ports posés dans un VLAN inexistant ne " +
                  "commutent rien, et rien ne le signalerait." +
                  '<div style="margin-top:8px"><button class="btn plan-vers-gabarits" type="button">Aller aux gabarits VLAN</button></div>' +
                  "</div>"
                : "") +
            '<div class="nbx-banner">' + (sm.add || 0) + " à créer · " + (sm.set || 0) + " à modifier · " + (sm.remove || 0) +
            (canApply
                ? " en trop. Coche les actions à appliquer puis <b>« Appliquer la sélection »</b> — la config L2 du switch sera modifiée."
                : " en trop. <b>Commandes affichées, non envoyées</b> (lecture seule — application non supportée pour ce vendeur).") +
            (canApply && d.risky
                ? " <b>" + d.risky + " action(s)</b> touchent l'identité ou l'adressage de l'équipement, ou suppriment : décochées d'office."
                : "") +
            "</div>" +
            (applyBtn ? '<div class="sw-actions">' + applyBtn + "</div>" : "") +
            (rows ? '<table class="sw-tbl"><thead><tr><th></th><th>Action</th><th>Type</th><th>Commande / différence</th></tr></thead><tbody>' + rows + "</tbody></table>"
                  : '<div class="nbx-ok">✓ Aucune différence — l\'actif correspond au profil.</div>');
        c.querySelector(".prof-back").onclick = renderConfigs;
        const ab = c.querySelector(".prof-apply"); if (ab) ab.onclick = () => applyProfile(pid, name, kind);
        const tg = c.querySelector(".prof-appr-toggle");
        if (tg) tg.onclick = () => {
            const boxes = c.querySelectorAll(".prof-appr"), all = Array.from(boxes).every((b) => b.checked);
            boxes.forEach((b) => (b.checked = !all));
        };
    }
    async function applyProfile(pid, name, kind) {
        kind = kind || "profile";
        const c = $("#sw-content");
        const keys = Array.from(c.querySelectorAll(".prof-appr:checked")).map((x) => x.value);
        if (!keys.length) { CTX.toast("Aucune action cochée.", "error"); return; }
        if (!confirm("Appliquer " + keys.length + " action(s) sur « " + name + " » ?\nLa config L2 (VLAN / ports) du switch va être modifiée.")) return;
        c.querySelectorAll(".prof-apply").forEach((b) => { b.disabled = true; b.textContent = "Application…"; });
        try {
            const r = await CTX.api("switches/" + curId + "/" + DIFF_BASE[kind] + "/" + pid + "/apply", { body: { keys } });
            CTX.toast(r.applied + " action(s) appliquée(s)" + (r.failed ? " · " + r.failed + " échec(s)" : "") +
                (r.skipped ? " · " + r.skipped + " sautée(s)" : "") +
                (r.snapshot ? " · point de restauration créé" : "") + ".", r.failed ? "error" : "info");
            diffProfile(pid, name, kind);   // recalcule le diff → montre ce qui reste
        } catch (e) { CTX.toast(e.message, "error"); diffProfile(pid, name, kind); }
    }
    async function delProfile(pid) {
        if (!confirm("Supprimer ce profil de config ?")) return;
        try { await CTX.api("config-profiles/" + pid, { method: "DELETE" }); renderConfigs(); }
        catch (e) { CTX.toast(e.message, "error"); }
    }
    // ── Points de restauration (snapshot/rollback L2, sans reboot) ──
    async function createSnapshot() {
        try { await CTX.api("switches/" + curId + "/snapshots", { body: { reason: "snapshot manuel" } }); CTX.toast("Point de restauration créé.", "info"); renderConfigs(); }
        catch (e) { CTX.toast(e.message, "error"); }
    }
    async function restoreSnapshot(rid, when) {
        if (!confirm("Restaurer l'état L2 du « " + when + " » ?\nLa config VLAN/ports actuelle sera remplacée — sans redémarrage.")) return;
        try { const r = await CTX.api("switches/" + curId + "/snapshots/" + rid + "/restore", { body: {} }); CTX.toast((r.restored || 0) + " bloc(s) restauré(s) — sans reboot.", "info"); }
        catch (e) { CTX.toast(e.message, "error"); }
    }
    async function delSnapshot(rid) {
        if (!confirm("Supprimer ce point de restauration ?")) return;
        try { await CTX.api("switches/" + curId + "/snapshots/" + rid, { method: "DELETE" }); renderConfigs(); }
        catch (e) { CTX.toast(e.message, "error"); }
    }

    // ── Ports : faceplate (vue matériel) ou liste, + panneau de détail latéral ──
    const portState = (p) => !p.enabled ? "off" : (p.link === "up" ? "up" : "down");
    const portIndex = (p) => { const m = /(\d+)\s*$/.exec(p.name || ""); return m ? parseInt(m[1]) : 0; };

    // Débit en Gigabit lisible : "25G" tel quel, Mbps numérique → "1G"/"100G", "auto" inchangé.
    function gbps(s) {
        if (!s) return "—";
        s = String(s).trim();
        if (/g$/i.test(s)) return s.toUpperCase();
        const n = parseInt(s, 10);
        if (isNaN(n)) return s;
        return n >= 1000 ? (n / 1000) + "G" : n + "M";
    }
    // Extrait les réglages PTP d'un bloc de config CLI (pré-remplissage des champs).
    function parsePtp(cfg) {
        const out = { enabled: false, profile: "", sync: "", announce: "", delayreq: "" };
        if (!cfg) return out;
        out.enabled = /(^|\n)\s*ptp\s*(\n|$)/.test(cfg);
        let m;   // intervalle = profil optionnel (ex. smpte-2059-2) puis la valeur
        if ((m = /ptp sync interval (?:(\S+) )?(-?\d+)/.exec(cfg))) { if (m[1]) out.profile = m[1]; out.sync = m[2]; }
        if ((m = /ptp announce interval (?:(\S+) )?(-?\d+)/.exec(cfg))) { if (m[1]) out.profile = m[1]; out.announce = m[2]; }
        if ((m = /ptp delay-request minimum interval (?:(\S+) )?(-?\d+)/.exec(cfg))) { if (m[1]) out.profile = m[1]; out.delayreq = m[2]; }
        return out;
    }

    function renderPortsTab() {
        if (!ports.length) { $("#sw-content").innerHTML = '<div class="sw-empty">Aucun port.</div>'; return; }
        if (portMode === "photo" && !hasImage) portMode = "face";
        const s = cur() || {};
        const place = [s.location, s.room, s.rack, s.unit].filter(Boolean).map(esc).join(" · ");
        const head = '<div class="sw-ports-head">' +
            '<div class="sw-head-id"><span class="sw-model">' + esc(model || "Switch") + (osVer ? " · " + esc(osVer) : "") + "</span>" +
            (place ? '<div class="sw-place">📍 ' + place + "</div>" : "") + "</div>" +
            '<span class="sw-head-tools"><span class="sw-fresh-wrap" id="sw-fresh">' + freshnessHtml() + "</span>" +
            '<button class="btn btn-sm sw-refresh" type="button" title="Forcer une lecture live">↻</button>' +
            (capsList.includes("config_cli") ? '<button class="btn btn-sm sw-console" type="button" title="Exécuter des commandes globales">⌨ Console CLI</button>' : "") +
            (capsList.includes("save_startup") ? '<button class="btn btn-sm btn-green sw-savestartup" type="button" ' +
                'title="Rendre la configuration courante persistante — la startup actuelle est archivée avant">' +
                '\ud83d\udcbe Enregistrer la config</button>' : "") +
            "</span>" +
            '<span class="sw-modes">' +
            '<button class="sw-mode' + (portMode === "face" ? " active" : "") + '" data-m="face">Faceplate</button>' +
            (hasImage ? '<button class="sw-mode' + (portMode === "photo" ? " active" : "") + '" data-m="photo">Photo</button>' : "") +
            '<button class="sw-mode' + (portMode === "list" ? " active" : "") + '" data-m="list">Liste</button>' +
            "</span></div>";
        const enPile = stack.length > 1 && portMode !== "list";
        const left = enPile ? pileHtml(portMode) :
            (portMode === "face" ? faceplateHtml() : (portMode === "photo" ? photoHtml() : listHtml()));
        $("#sw-content").innerHTML = head + '<div class="sw-ports-body"><div class="sw-switch-view">' + left + "</div>" + detailHtml() + "</div>";
        $("#sw-content").querySelectorAll(".sw-mode").forEach((b) => b.onclick = () => { portMode = b.dataset.m; renderPortsTab(); });
        $("#sw-content").querySelectorAll(".sw-pport, .sw-port, .sw-zone[data-i]").forEach((b) =>
            b.onclick = () => { selPort = Number(b.dataset.i); renderPortsTab(); });
        const rf = $("#sw-content").querySelector(".sw-refresh");
        if (rf) rf.onclick = () => loadCurrent({ fresh: true });
        const cs = $("#sw-content").querySelector(".sw-console");
        if (cs) cs.onclick = openCliConsole;
        const ss = $("#sw-content").querySelector(".sw-savestartup");
        if (ss) ss.onclick = saveStartup;
        wireDetail();
    }

    // `copy running-config startup-config` — mais jamais seul. Le serveur archive d'abord la
    // startup en place (cf. _save_startup) : l'écriture est irréversible et NX-OS n'en garde
    // aucun exemplaire. On annonce donc les DEUX gestes, dans l'ordre, plutôt qu'un « Enregistrer »
    // qui laisserait croire qu'on ne détruit rien.
    async function saveStartup() {
        const s = cur() || {};
        if (!confirm("Enregistrer la configuration de « " + (s.name || "ce switch") + " » ?\n\n" +
            "1. la startup-config actuelle est archivée dans l'outil ;\n" +
            "2. puis « copy running-config startup-config » la remplace.\n\n" +
            "L'étape 2 est irréversible sur l'équipement — l'archive de l'étape 1 est le seul retour possible.")) return;
        const btn = $("#sw-content").querySelector(".sw-savestartup");
        if (btn) { btn.disabled = true; btn.textContent = "Enregistrement…"; }
        try {
            const r = await CTX.api("switches/" + curId + "/save-startup", { body: {} });
            const ko = Math.max(1, Math.round((r.backup_size || 0) / 1024));
            CTX.toast(r.backup_empty
                ? "✅ Config enregistrée. (Aucune startup à archiver : elle n'avait jamais été écrite.)"
                : "✅ Config enregistrée. Startup précédente archivée (" + ko + " Ko).", "info");
        } catch (e) {
            // Le serveur renonce à écrire s'il n'a pas pu archiver : le message le dit, on le
            // relaie tel quel plutôt que de le résumer en « échec ».
            CTX.toast("❌ " + e.message, "error");
        } finally {
            if (btn) { btn.disabled = false; btn.textContent = "\ud83d\udcbe Enregistrer la config"; }
        }
    }

    function portCell(p, style) {
        const i = ports.indexOf(p);
        const t = "Eth " + portIndex(p) + " · " + p.name + " · " +
            (p.enabled ? (p.link === "up" ? "actif" : "lien down") : "admin-off") +
            " · VLAN " + (p.vlan == null ? "?" : p.vlan) + (p.speed ? " · " + p.speed : "") + (p.desc ? " · " + p.desc : "") +
            (p.trunk ? " · TRUNK (VLAN tagués)" : "");
        return '<button type="button" class="sw-pport ' + portState(p) + (p.uplink ? " uplink" : "") +
            (p.trunk ? " trunk" : "") + (i === selPort ? " sel" : "") + '" data-i="' + i + '"' + (style ? ' style="' + style + '"' : "") +
            ' title="' + esc(t) + '"><span>' + portIndex(p) + "</span></button>";
    }

    function faceLegend() {
        if (sansLegende) return "";             // pile : une seule légende, sous le dernier membre
        return '<div class="sw-legend"><span><i class="d up"></i>actif</span><span><i class="d down"></i>down</span>' +
            '<span><i class="d off"></i>admin-off</span><span><i class="d trunk"></i>trunk</span>' +
            (lowLabel ? '<span class="sw-legend-grp">petits&nbsp;: ' + esc(lowLabel) + "</span>" : "") +
            (highLabel ? '<span class="sw-legend-grp"><i class="d ul"></i>grands&nbsp;: ' + esc(highLabel) + "</span>" : "") +
            "</div>";
    }

    // Faceplate calé sur les port_blocks (même géométrie que la photo) : chaque bloc devient
    // une grille rows×cols, les ports placés par le même calcul (r,c) que blockCells. Un port
    // de la plage absent des ports lus est rendu en cellule grisée (la grille reste fidèle).
    function faceCell(num, col, row) {
        const pos = "grid-column:" + col + ";grid-row:" + row;
        const p = portByNum(num);
        if (!p) return '<button type="button" class="sw-pport down" disabled style="' + pos +
            ';opacity:.35" title="Eth ' + num + ' (non listé)"><span>' + num + "</span></button>";
        return portCell(p, pos);
    }

    // Place le k-ième port (0-based) d'un bloc en {r,c} selon le sens :
    //  - "row"    : rangées, 1-N en haut (ligne par ligne)
    //  - "col"    : colonnes, impair en HAUT (colonne par colonne)
    //  - "colrev" : colonnes, impair en BAS (ex. MikroTik) — rangées inversées dans la colonne
    function blockRC(b, k) {
        if (b.order === "row") return { r: Math.floor(k / b.cols), c: k % b.cols };
        const c = Math.floor(k / b.rows), rr = k % b.rows;
        return { c: c, r: b.order === "colrev" ? (b.rows - 1 - rr) : rr };
    }

    // Liste ordonnée des "slots" d'un bloc → [{p (port|null), num}].
    //  - mode FILTRE (b.cls = classe cuivre/sfp, ou b.pat = motif de nom) : sélectionne les ports
    //    correspondants, triés par n° (résolution par NOM → pas de collision SFP↔cuivre).
    //  - mode NUMÉRIQUE (défaut, rétro-compat) : un slot par n° b.first..b.last (portByNum).
    // Famille d'un port pour le filtrage des blocs : les plages « Types de ports » du modèle
    // d'abord — seul endroit qui sépare SFP+, SFP28 et QSFP, puisque SwOS rend un simple nombre
    // de ports optiques — puis la classe physique lue sur l'équipement, puis le nom.
    function portFamily(p) {
        const n = portIndex(p);
        const plages = portTypes || [];
        for (const pl of plages) {
            if (n >= pl.first && n <= pl.last) {
                return { Eth: "copper", SFP: "sfp", S28: "sfp28", QSFP: "qsfp" }[pl.type] || "";
            }
        }
        const nom = (p.name || "").toLowerCase();
        if (nom.includes("qsfp")) return "qsfp";
        if (nom.includes("sfp28")) return "sfp28";
        return (p.kind || "copper") === "sfp" ? "sfp" : "copper";
    }

    // Sélection par filtre. `usePat` permet de rejouer la sélection SANS le motif de nom (cf.
    // blockPorts) : c'est le premier barreau de l'échelle de repli.
    function blockFilter(b, usePat) {
        const pat = usePat ? (b.pat || "").toLowerCase() : "";
        // Plafonne à la capacité de la grille (rows×cols) pour que le bloc garde la taille
        // dessinée ; `first` = offset 1-based dans la liste filtrée (permet plusieurs blocs
        // d'une même classe, ex. cuivre avant/arrière).
        const start = Math.max(0, (b.first || 1) - 1);
        const cap = Math.max(1, (b.rows || 1) * (b.cols || 1));
        return vuePorts().filter((p) =>
            (!b.cls || portFamily(p) === b.cls) &&
            (!pat || (p.name || "").toLowerCase().includes(pat))
        ).slice().sort((a, z) => portIndex(a) - portIndex(z))
         .slice(start, start + cap).map((p) => ({ p: p, num: portIndex(p) }));
    }

    function blockNumeric(b) {
        const out = [];
        for (let num = b.first; num <= b.last; num++) out.push({ p: portByNum(num), num: num });
        return out;
    }

    // Compteurs du DERNIER rendu, remis à zéro par chaque vue : blocs résolus par repli, et
    // blocs restés VIDES. Les seconds comptent autant que les premiers — un bloc vide ne se
    // dessine pas, donc un port entier peut manquer du faceplate sans que rien ne le dise.
    let blockFallbacks = 0, blockEmpties = 0;

    // Un filtre qui ne sélectionne rien ne se VOIT pas : le bloc se dessine vide, sans le moindre
    // indice, et l'outil a l'air cassé. Vu sur un Nexus 93180YC dont le mapping filtrait sur
    // « SFP28 » alors que NX-OS nomme ses ports « Ethernet1/x » — les 6 blocs sélectionnaient
    // 0 port sur 54, et le faceplate était un cadre vide.
    // On dégrade donc par étapes, de la plus sûre à la plus grossière, et on AVERTIT (cf.
    // mapWarnHtml) : jamais de repli muet, sinon on troque une panne visible contre un mapping
    // faux et silencieux.
    //   1. lâcher le MOTIF, garder la classe — couvre la dérive de nommage d'une famille
    //      d'équipements à l'autre, et la simple faute de frappe ;
    //   2. lâcher tout et retomber sur la plage de numéros first..last.
    // L'ordre n'est pas négociable : l'étape 2 rouvre la collision SFP↔cuivre que le mode filtre
    // existe précisément pour éviter (sur un hEX, « sfp1 » et « ether1 » portent tous deux le
    // n° 1). Elle n'est tentée qu'une fois la classe seule épuisée, c'est-à-dire quand
    // l'équipement ne renseigne AUCUNE famille exploitable — le cas du NX-API, qui ne remonte
    // ni `kind` ni plages « Types de ports ».
    function blockPorts(b) {
        if (!(b.cls || b.pat)) return blockNumeric(b);
        const sel = blockFilter(b, true);
        if (sel.length) return sel;
        if (b.cls && b.pat) {
            const parClasse = blockFilter(b, false);
            if (parClasse.length) { blockFallbacks++; return parClasse; }
        }
        const parNumero = blockNumeric(b);
        if (parNumero.some((s) => s.p)) { blockFallbacks++; return parNumero; }
        blockEmpties++;                  // rien nulle part : on le dira, plutôt que de l'escamoter
        return sel;
    }

    // Le faceplate est juste, mais le mapping du modèle ne l'est pas : on le dit. « On avertit
    // sans bloquer » — masquer le repli laisserait un mapping faux se propager d'un modèle à
    // l'autre par l'export de catalogue.
    function mapWarnHtml() {
        if (!blockFallbacks && !blockEmpties) return "";
        const msg = [];
        if (blockFallbacks) {
            msg.push(blockFallbacks + (blockFallbacks > 1 ? " blocs ne correspondent" : " bloc ne correspond") +
                " à aucun port par sa classe ou son motif de nom — repli sur les numéros de port");
        }
        // Un bloc vide vient le plus souvent d'un `first` saisi comme NUMÉRO de port alors qu'en
        // mode filtre c'est un OFFSET dans la liste filtrée : sur un hEX PoE, le bloc SFP noté
        // « du port 6 au 6 » demandait le 6ᵉ élément d'une liste qui n'en compte qu'un, et le
        // port trunk restait introuvable au faceplate.
        if (blockEmpties) {
            msg.push(blockEmpties + (blockEmpties > 1 ? " blocs restent vides" : " bloc reste vide") +
                " — aucun port ne leur correspond (en mode filtre, « du port N » est un rang dans" +
                " la liste filtrée, pas un numéro de port)");
        }
        return '<div class="sw-map-warn">\u26a0 Mapping à revoir : ' + msg.join(" ; ") +
            ". À corriger dans Modèles → Mapper.</div>";
    }

    function faceEmpty(num, pos) {
        return '<button type="button" class="sw-pport down" disabled style="' + pos +
            ';opacity:.35" title="' + (num ? "Eth " + num : "—") + ' (non listé)"><span>' + (num || "") + "</span></button>";
    }

    function faceplateFromBlocks() {
        blockFallbacks = blockEmpties = 0;
        // Ordre gauche→droite calqué sur la position x des blocs dans la photo.
        const blocks = portBlocks.slice().sort((a, b) => (a.x || 0) - (b.x || 0)).map((b) => {
            const slots = blockPorts(b), cells = [];
            for (let k = 0; k < slots.length; k++) {
                const { r, c } = blockRC(b, k), pos = "grid-column:" + (c + 1) + ";grid-row:" + (r + 1);
                cells.push(slots[k].p ? portCell(slots[k].p, pos) : faceEmpty(slots[k].num, pos));
            }
            return '<div class="sw-fb-block" style="grid-template-columns:repeat(' + b.cols +
                ",auto);grid-template-rows:repeat(" + b.rows + ',auto)">' + cells.join("") + "</div>";
        }).join("");
        return '<div class="sw-face-panel sw-fb">' + blocks + "</div>" + faceLegend() + mapWarnHtml();
    }

    function faceplateHtml() {
        // Si un mapping existe, le faceplate suit sa logique (rangées/colonnes/ordre par bloc).
        if (portBlocks && portBlocks.length) return faceplateFromBlocks();
        // Repli : quinconce générique 2 rangées + uplinks distincts.
        const access = vuePorts().filter((p) => !p.uplink).slice().sort((a, b) => portIndex(a) - portIndex(b));
        const uplinks = vuePorts().filter((p) => p.uplink).slice().sort((a, b) => portIndex(a) - portIndex(b));
        const top = access.filter((p) => portIndex(p) % 2 === 1).map((p) => portCell(p)).join("");
        const bot = access.filter((p) => portIndex(p) % 2 === 0).map((p) => portCell(p)).join("");
        const up = uplinks.map((p) => portCell(p)).join("");
        return '<div class="sw-face-panel">' +
            '<div class="sw-face-access"><div class="sw-face-row">' + top + '</div><div class="sw-face-row">' + bot + "</div></div>" +
            (up ? '<div class="sw-face-uplinks">' + up + "</div>" : "") + "</div>" +
            faceLegend();
    }

    // Géométrie d'un bloc de mapping → cellules (en % de l'image) pour chaque port.
    // Géométrie PURE d'un bloc → une cellule par position {k, left, top, w, h}, INDÉPENDANTE des
    // ports live (l'éditeur mappe un modèle, souvent sans switch connecté). Le nombre de cellules :
    // mode filtre → rows×cols ; mode numérique → first..last. La résolution vers les vrais ports
    // (vue live) se fait par-dessus via blockPorts() (par objet, pas par n° → pas de collision).
    function blockGeom(b) {
        const out = [], cw = b.w / b.cols, ch = b.h / b.rows;
        const count = (b.cls || b.pat) ? Math.max(1, (b.rows || 1) * (b.cols || 1)) : (b.last - b.first + 1);
        for (let k = 0; k < count; k++) {
            const { r, c } = blockRC(b, k);
            out.push({ k: k, left: (b.x + c * cw) * 100, top: (b.y + r * ch) * 100, w: cw * 100, h: ch * 100 });
        }
        return out;
    }
    const portByNum = (n) => vuePorts().find((x) => portIndex(x) === n);
    function zoneTitle(p, num) {
        if (!p) return "Eth " + num + " · (non listé)";
        return p.name + " · " + (p.enabled ? (p.link === "up" ? "actif" : "down") : "admin-off") +
            " · VLAN " + (p.vlan == null ? "?" : p.vlan) + (p.speed ? " · " + gbps(p.speed) : "") +
            (p.desc ? " · " + p.desc : "");
    }

    function photoHtml() {
        const url = "/api/tools/switch_ports/models/" + encodeURIComponent(modelKey) + "/image";
        if (!portBlocks.length) {
            return '<div class="sw-photo"><img src="' + url + '" alt="' + esc(model) + '"></div>' +
                '<div class="sw-legend">Photo non mappée — Modèles → Mapper pour rendre les ports cliquables.</div>';
        }
        let zones = "";
        blockFallbacks = blockEmpties = 0;
        const inset = 0.12;
        portBlocks.forEach((b) => {
            const slots = blockPorts(b);                 // ports réels alignés sur la géométrie
            blockGeom(b).forEach((cell) => {
                const slot = slots[cell.k], p = slot ? slot.p : null;
                const num = slot ? slot.num : (b.first + cell.k);
                const cls = p ? portState(p) : "down";
                const left = cell.left + cell.w * inset / 2, top = cell.top + cell.h * inset / 2;
                const w = cell.w * (1 - inset), h = cell.h * (1 - inset);
                zones += '<button type="button" class="sw-zone ' + cls + (p && p.trunk ? " trunk" : "") + (p && ports.indexOf(p) === selPort ? " sel" : "") + '" ' +
                    'style="left:' + left.toFixed(2) + "%;top:" + top.toFixed(2) + "%;width:" + w.toFixed(2) + "%;height:" + h.toFixed(2) + '%" ' +
                    (p ? ('data-i="' + ports.indexOf(p) + '" title="' + esc(zoneTitle(p, num)) + '"') : "disabled") + "></button>";
            });
        });
        return '<div class="sw-photo sw-photo-map"><img src="' + url + '" alt="' + esc(model) + '">' + zones + "</div>" +
            '<div class="sw-legend"><span><i class="d up"></i>actif</span><span><i class="d down"></i>down</span>' +
            '<span><i class="d off"></i>admin-off</span><span><i class="d trunk"></i>trunk</span> — clic = configurer</div>' +
            mapWarnHtml();
        // (en pile, la légende de la photo est retirée par pileHtml — cf. sansLegende)
    }

    // ── Pile : une face par membre, dans l'ordre de la pile ──
    // Relevé sur une pile client de 5 × C9200L-48T-4X : les 260 ports s'étalaient sur UNE face,
    // les « 1 » des cinq membres superposés. Chaque membre a désormais sa face, son rôle, son
    // état, et ses deux ports de pile : un câble de pile coupé met la pile en demi-anneau — plus
    // aucune redondance, sans aucune perte de service, donc sans que personne ne le remarque.
    function pileHtml(mode) {
        const ko = [];
        stack.forEach((m) => (m.stack_ports || []).forEach((st, i) => {
            if (!/^ok$/i.test(st)) ko.push("switch " + m.member + " port " + (i + 1) + " (" + st + ")");
        }));
        let html = ko.length
            ? '<div class="sw-stk-alerte">⚠ Anneau de pile ouvert : ' + esc(ko.join(", ")) +
              " — la pile fonctionne sans redondance.</div>" : "";
        sansLegende = true;
        try {
            stack.forEach((m) => {
                facePorts = ports.filter((p) => p.member === m.member);
                const pret = /^ready$/i.test(m.state || "");
                const anneau = (m.stack_ports || []).map((st, i) =>
                    '<span class="sw-stk-port ' + (/^ok$/i.test(st) ? "ok" : "ko") + '" title="Port de pile ' + (i + 1) +
                    (m.neighbors && m.neighbors[i] ? " → switch " + esc(m.neighbors[i]) : "") + '">⇄' + (i + 1) + " " + esc(st) + "</span>").join("");
                // Photo seulement si le membre est du modèle photographié (une pile peut mêler les modèles).
                const photo = mode === "photo" && (!m.model || !model || m.model === model);
                const corps = facePorts.length ? (photo ? photoHtml().replace(/<div class="sw-legend">.*?<\/div>/, "") : faceplateHtml())
                    : '<div class="sw-empty">Aucun port lu pour ce membre' + (m.state ? " (état : " + esc(m.state) + ")" : "") + ".</div>";
                html += '<div class="sw-stk-membre' + (pret ? "" : " sw-stk-ko") + (m.active ? " sw-stk-actif" : "") + '">' +
                    '<div class="sw-stk-tete"><b>Switch ' + esc(String(m.member)) + "</b>" +
                    '<span class="sw-tag">' + esc(m.role || "?") + "</span>" +
                    (m.model ? "<span>" + esc(m.model) + "</span>" : "") +
                    (m.serial ? '<span class="muted">' + esc(m.serial) + "</span>" : "") +
                    '<span class="sw-stk-etat">' + esc(m.state || "") + "</span>" + anneau + "</div>" + corps + "</div>";
            });
        } finally { facePorts = null; sansLegende = false; }
        return html + faceLegend();
    }

    function listHtml() {
        return '<div class="sw-grid">' + ports.map((p, i) =>
            '<button type="button" class="sw-port ' + portState(p) + (p.trunk ? " trunk" : "") + (i === selPort ? " sel" : "") + '" data-i="' + i +
            '" title="' + esc(zoneTitle(p, portIndex(p))) + '">' +
            '<div class="sw-name"><span class="sw-link ' + esc(p.link) + '"></span>' + esc(p.name) + (p.uplink ? " ↑" : "") + (p.trunk ? ' <span class="sw-trunk-tag">TRUNK</span>' : "") + "</div>" +
            '<div class="sw-meta">VLAN ' + esc(p.vlan == null ? "?" : p.vlan) + (p.speed ? " · " + esc(p.speed) : "") + (p.desc ? " · " + esc(p.desc) : "") + "</div>" +
            "</button>").join("") + "</div>";
    }

    function detailHtml() {
        const p = (selPort != null) ? ports[selPort] : null;
        if (!p) return '<aside class="sw-detail"><div class="meta">Cliquez un port pour voir ses détails, ou utilisez ⌨ Console CLI pour des commandes globales.</div></aside>';
        const st = !p.enabled ? "administrativement désactivé" : (p.link === "up" ? "lien actif" : "lien inactif");
        // Carte 1 : identité + réglages de base (contrôles édit. gated par capacité — lecture
        // seule pour SwOS : VLAN/desc affichés en texte, pas de bouton activer/désactiver).
        const canVlan = capsList.includes("vlan"), canDesc = capsList.includes("desc"), canAdmin = capsList.includes("admin"), canTrunk = capsList.includes("trunk");
        const canSpeed = capsList.includes("speed") && (p.speed_options || []).length;
        let cards = '<div class="sw-detail-card">' +
            "<h4>" + esc(p.name) + ' <span class="sw-tag">' + esc(p.uplink ? highLabel : lowLabel) + "</span></h4>" +
            (capsList.includes("volatile_write")
                ? '<div class="sw-hint sw-volatile">Écriture SNMP : les réglages s\'appliquent tout de suite mais ne sont pas enregistrés sur le switch — un redémarrage les efface.</div>'
                : "") +
            '<div class="sw-kv"><span>État</span><b class="' + portState(p) + '">' + esc(st) + "</b></div>" +
            '<div class="sw-kv"><span>Débit nominal</span><b id="sw-nominal">' + esc(gbps(p.speed)) + "</b></div>" +
            // Réglage du débit, sous le débit constaté : on lit ce que le port FAIT, puis on
            // choisit ce qu'il DOIT faire. Les modes viennent de l'équipement (`advertise`),
            // dans son vocabulaire et son ordre — « 1G-baseT-full », pas « 1 Gb/s » : c'est
            // ce que la propriété `speed` attend, et traduire exposerait à un refus.
            (canSpeed
                ? '<div class="sw-kv sw-speed-row"><span>Négociation</span>' +
                  '<span class="sw-inline"><label class="sw-auto"><input type="checkbox" class="sw-autoneg"' +
                  (p.auto_neg === false ? "" : " checked") + "> auto</label>" +
                  '<select class="sw-speed"' + (p.auto_neg === false ? "" : " disabled") + ">" +
                  // Chaque pilote fournit la VALEUR attendue par son équipement et le
                  // LIBELLÉ à montrer : « 1G-baseT-full » chez MikroTik, « 1000 » affiché
                  // « 1 Gb/s » chez Cisco. L'interface ne traduit rien.
                  (p.speed_options || []).map((o) =>
                      '<option value="' + esc(o.value) + '"' + (o.value === p.speed ? " selected" : "") + ">" +
                      esc(o.label) + "</option>").join("") +
                  '</select><button class="btn sw-speed-apply" type="button">OK</button></span></div>'
                : "") +
            '<div class="sw-kv"><span>VLAN</span>' + (canVlan
                ? '<span class="sw-inline"><input class="sw-vlan" type="number" value="' + esc(p.vlan == null ? "" : p.vlan) + '"><button class="btn sw-vlan-apply" type="button">OK</button></span>'
                : "<b>" + esc(p.vlan == null ? "—" : p.vlan) + "</b>") + "</div>" +
            '<div class="sw-kv"><span>Description</span>' + (canDesc
                ? '<span class="sw-inline"><input class="sw-desc" type="text" value="' + esc(p.desc || "") + '" placeholder="(aucune)"><button class="btn sw-desc-apply" type="button">OK</button></span>'
                : "<b>" + esc(p.desc || "—") + "</b>") + "</div>" +
            (canAdmin ? '<div class="sw-detail-actions"><button class="btn ' + (p.enabled ? "btn-red" : "btn-green") + ' sw-admin" type="button">' +
                (p.enabled ? "Désactiver le port" : "Activer le port") + "</button></div>" : "") +
            "</div>";
        // Carte Trunk : rendre le port membre tagué de plusieurs VLAN (le mgmt est toujours inclus).
        if (canTrunk) {
            cards += '<div class="sw-detail-card"><div class="sw-card-title">Trunk (VLAN tagués)</div>' +
                '<div class="muted" style="font-size:.8em;margin-bottom:6px">Rend ce port membre <b>tagué</b> des VLAN cochés (le VLAN de management est <b>toujours inclus</b>, non retirable). Remplace la config d\'accès du port.</div>' +
                '<button class="btn sw-trunk-load" type="button">' +
                (p.trunk ? "Modifier la configuration trunk…" : "Configurer en trunk…") + "</button>" +
                '<div class="sw-trunk-panel" hidden></div></div>';
        }
        // Carte 2 : Statistiques (paquets/octets/débit/erreurs) — remplie par loadPortStats
        if (capsList.includes("counters") || vendor === "sim") {
            cards += '<div class="sw-detail-card"><div class="sw-card-title sw-stats-title">Statistiques' +
                (canAdmin ? '<button class="btn btn-sm sw-clear-cntr" type="button" title="Remettre à zéro les compteurs (paquets/octets/erreurs) de l\'interface">⟲ Réinit. compteurs</button>' : "") + "</div>" +
                '<div id="sw-stats" class="sw-stats"><span class="meta">chargement…</span></div></div>';
        }
        // Carte 3 : Transceiver (SFP + DOM) — capacité "transceiver" (Cisco/sim, pas MikroTik)
        if (capsList.includes("transceiver")) {
            cards += '<div class="sw-detail-card"><div class="sw-card-title">Transceiver</div>' +
                '<div id="sw-xcvr" class="sw-stats"><span class="meta">chargement…</span></div></div>';
        }
        // Carte Supervision : activer un moniteur (seuil) sur une métrique de ce port (opt-in).
        if (capsList.includes("counters") || capsList.includes("transceiver")) {
            cards += '<div class="sw-detail-card"><div class="sw-card-title">Supervision</div>' +
                '<div class="muted" style="font-size:.8em;margin-bottom:6px">Surveiller une métrique de ce port avec un seuil. Les alertes apparaissent dans <b>Supervision</b> (barre d\'outils).</div>' +
                '<button class="btn sw-monitor-add" type="button">🔔 Surveiller…</button></div>';
        }
        // Carte 4 : PTP
        if (caps.ptp_supported) {
            cards += '<div class="sw-detail-card"><div class="sw-card-title">PTP</div>' +
                '<label class="sw-chk"><input type="checkbox" class="sw-ptp-on ios-toggle"> Activé sur le port</label>' +
                '<div class="sw-ptp-grid">' +
                '<label>Profil</label><select class="sw-ptp-prof">' +
                ["smpte-2059-2", "default", "aes67", "8275-1"].map((p) => '<option value="' + p + '">' + p + "</option>").join("") + "</select>" +
                '<label>Sync interval</label><input class="sw-ptp-sync" type="number" placeholder="-3">' +
                '<label>Announce interval</label><input class="sw-ptp-ann" type="number" placeholder="0">' +
                '<label>Delay-request min</label><input class="sw-ptp-dly" type="number" placeholder="-3">' +
                '</div><button class="btn btn-blue sw-ptp-apply" type="button">Appliquer PTP</button>' +
                '<div class="muted" style="margin-top:6px;font-size:.78em">Profil inclus dans chaque intervalle (ex. <code>smpte-2059-2</code>). Intervalles en log2, plages limitées — typique 2059-2 : sync <b>−3</b>, announce <b>0</b>, delay-req <b>−3</b>.</div></div>';
        }
        // Carte 5 : CLI — pleine largeur, sous le reste (2 sous-colonnes : extrait | commandes)
        if (capsList.includes("config_cli")) {
            cards += '<div class="sw-detail-card sw-cli-card"><div class="sw-card-title">Config (CLI) — ' + esc(p.name) + "</div>" +
                '<div class="sw-cli-cfg"><div class="sw-cli-sub">running-config de l\'interface</div>' +
                '<pre class="sw-cfg" id="sw-pcfg">chargement…</pre></div>' +
                '<div class="sw-cli-cmd"><div class="sw-cli-sub">Commandes sur l\'interface</div>' +
                '<textarea class="sw-ifcli" rows="4" spellcheck="false" placeholder="ex.\nmtu 9216\nspanning-tree port type edge"></textarea>' +
                '<button class="btn btn-blue sw-ifcli-run" type="button">Exécuter sur ' + esc(p.name) + "</button>" +
                '<pre class="sw-cli-out" id="sw-ifcli-out" hidden></pre>' +
                '<div class="muted sw-cli-note">Appliqué sous <code>interface ' + esc(p.name) + "</code> · chaque envoi est journalisé (utilisateur + commande).</div></div></div>";
        }
        return '<aside class="sw-detail"><div class="sw-detail-grid">' + cards + "</div></aside>";
    }

    function wireDetail() {
        if (selPort == null) return;
        const c = $("#sw-content");
        const admin = c.querySelector(".sw-admin");
        if (admin) admin.onclick = () => toggleAdmin(selPort);
        const tload = c.querySelector(".sw-trunk-load");
        if (tload) tload.onclick = () => loadTrunkPanel(selPort);
        const madd = c.querySelector(".sw-monitor-add");
        if (madd) madd.onclick = () => monitorModal(ports[selPort].name);
        // VLAN
        const vinp = c.querySelector(".sw-detail .sw-vlan"), vapply = c.querySelector(".sw-vlan-apply");
        const vDo = () => { if (vinp) setVlan(selPort, vinp.value); };
        if (vapply) vapply.onclick = vDo;
        if (vinp) vinp.onkeydown = (e) => { if (e.key === "Enter") vDo(); };
        // Débit : la case pilote l'accès à la liste, le bouton envoie l'ensemble.
        const auto = c.querySelector(".sw-autoneg"), sel = c.querySelector(".sw-speed"),
              sapply = c.querySelector(".sw-speed-apply");
        if (auto && sel) auto.onchange = () => { sel.disabled = auto.checked; };
        if (sapply) sapply.onclick = () => setSpeed(selPort, !auto || auto.checked, sel && sel.value);
        // Description
        const dinp = c.querySelector(".sw-desc"), dapply = c.querySelector(".sw-desc-apply");
        const dDo = () => { if (dinp) setDesc(selPort, dinp.value); };
        if (dapply) dapply.onclick = dDo;
        if (dinp) dinp.onkeydown = (e) => { if (e.key === "Enter") dDo(); };
        // PTP
        const papply = c.querySelector(".sw-ptp-apply");
        if (papply) papply.onclick = () => applyPtp(selPort);
        // CLI custom sur l'interface
        const clirun = c.querySelector(".sw-ifcli-run");
        if (clirun) clirun.onclick = () => runInterfaceCli(selPort);
        // Stats live + Config CLI + pré-remplissage PTP depuis la config réelle
        const clr = c.querySelector(".sw-clear-cntr");
        if (clr) clr.onclick = () => clearCounters(selPort);
        loadPortStats(ports[selPort].name);
        loadPortConfig(ports[selPort].name);
    }

    // ── Statistiques (paquets/débit/erreurs) + Transceiver (deux cartes) ──
    const kv = (k, v, cls) => '<div class="sw-kv"><span>' + esc(k) + '</span><b' + (cls ? ' class="' + cls + '"' : "") + ">" + v + "</b></div>";
    const fmtNum = (n) => (n == null ? "—" : Number(n).toLocaleString("fr-FR"));
    const fmtBytes = (b) => { b = Number(b || 0); const u = ["o", "Ko", "Mo", "Go", "To", "Po"]; let k = 0; while (b >= 1024 && k < u.length - 1) { b /= 1024; k++; } return b.toFixed(k ? 1 : 0) + " " + u[k]; };
    const fmtSince = (v) => { v = (v || "").trim(); return '<span class="sw-sub2">(' + (!v || v.toLowerCase() === "never" ? "depuis le démarrage du switch" : "depuis " + esc(v)) + ")</span>"; };

    async function loadPortStats(name) {
        const sbox = $("#sw-stats"), xbox = $("#sw-xcvr");
        if (!sbox && !xbox) return;
        let d;
        try { d = await CTX.api("switches/" + curId + "/ports/stats?port=" + encodeURIComponent(name)); }
        catch (e) {
            const msg = '<span class="meta">Indisponible (' + esc(e.message) + ") — le conteneur doit être à jour (barre Docker → Migrer).</span>";
            if (sbox) sbox.innerHTML = msg; if (xbox) xbox.innerHTML = '<span class="meta">—</span>';
            return;
        }
        // « Débit nominal » (carte identité) : rempli avec la vitesse de lien si la liste des
        // ports ne le fournit pas (cas MikroTik, où le débit n'est pas dans /interface/ethernet).
        const nom = $("#sw-nominal"), rspeed = (d.rate || {}).speed;
        if (nom && rspeed && (!nom.textContent || nom.textContent === "—")) nom.textContent = rspeed;
        // ── Statistiques ──
        if (sbox) {
            const r = d.rate || {}, s = d.stats || {}, IN = s.in || {}, OUT = s.out || {}, E = s.errors || {}, L = s.load || {};
            const since = fmtSince(s.cleared_since);
            // Débit = valeur INSTANTANÉE (live, change chaque seconde).
            let h = '<div class="sw-card-sub">Débit (instantané)</div>' +
                kv("Bits/s Rx / Tx", esc(r.rx_summary || fmtBps(r.rx_bps)) + " / " + esc(r.tx_summary || fmtBps(r.tx_bps)));
            if (r.rx_pps || r.tx_pps) h += kv("Paquets/s Rx / Tx", esc(r.rx_pps || "—") + " / " + esc(r.tx_pps || "—"));
            if (r.speed) h += kv("Vitesse de lien", esc(r.speed) + (r.duplex ? " · " + esc(r.duplex) : ""));
            if (L.rx_pct != null) h += kv("Charge Rx / Tx", L.rx_pct + " % / " + L.tx_pct + " %", (L.rx_pct >= 80 || L.tx_pct >= 80) ? "sw-dom warn" : "");
            // Compteurs CUMULÉS depuis le dernier reset (totaux, pas un débit).
            if (IN.pkts != null) {
                h += '<div class="sw-card-sub">Paquets cumulés ' + since + "</div>" +
                    kv("Rx", fmtNum(IN.pkts) + '<span class="sw-sub2"> — uni ' + fmtNum(IN.ucast) + " · multi " + fmtNum(IN.mcast) + " · broad " + fmtNum(IN.bcast) + "</span>") +
                    kv("Tx", fmtNum(OUT.pkts) + '<span class="sw-sub2"> — uni ' + fmtNum(OUT.ucast) + " · multi " + fmtNum(OUT.mcast) + " · broad " + fmtNum(OUT.bcast) + "</span>") +
                    kv("Octets cumulés Rx / Tx", fmtBytes(IN.bytes) + " / " + fmtBytes(OUT.bytes));
            }
            const errs = [["CRC", E.crc], ["Giants", E.giants], ["Runts", E.runts], ["Overrun", E.overrun],
                ["Underrun", E.underrun], ["Rx err", E.in_err], ["Tx err", E.out_err],
                ["Rx drop", E.in_disc], ["Tx drop", E.out_disc]].filter((x) => x[1] != null);
            if (errs.length) {
                const any = errs.some((x) => x[1] > 0);
                h += '<div class="sw-card-sub">Erreurs cumulées ' + since + "</div>" + (any
                    ? errs.filter((x) => x[1] > 0).map((x) => kv(x[0], fmtNum(x[1]), "sw-dom warn")).join("")
                    : '<div class="sw-kv"><span>Aucune erreur</span><b class="sw-dom ok">✓</b></div>');
            }
            sbox.innerHTML = h;
        }
        // ── Transceiver ──
        if (xbox) {
            const x = d.transceiver || {};
            if (x.present) {
                let h = kv("Marque", esc(x.vendor || "—")) + kv("Référence", esc(x.part || "—")) +
                    kv("Type", esc(x.type || "—")) + kv("Série", esc(x.serial || "—") + (x.rev ? " · rev " + esc(x.rev) : ""));
                if (Array.isArray(x.dom) && x.dom.length) {
                    h += '<div class="sw-card-sub">DOM</div>' + x.dom.map((m) =>
                        kv(m.label, esc(m.value) + " " + esc(m.unit), "sw-dom " + esc(m.status))).join("");
                } else {
                    h += '<div class="meta sw-sub2">Pas de DOM (DAC/AOC ou cuivre).</div>';
                }
                xbox.innerHTML = h;
            } else {
                xbox.innerHTML = '<span class="meta">' + esc(x.state || "Aucun transceiver") + "</span>";
            }
        }
    }

    async function clearCounters(i) {
        const p = ports[i]; if (!p) return;
        if (!confirm("Remettre à zéro les compteurs (paquets, octets, erreurs) de " + p.name + " ?\nN'affecte pas le trafic ; le « depuis » repart de maintenant.")) return;
        try {
            await CTX.api("switches/" + curId + "/ports/clear-counters", { body: { port: p.name } });
            CTX.toast(p.name + " — compteurs réinitialisés", "info");
            loadPortStats(p.name);   // recharge immédiatement (totaux ~0, « depuis » récent)
        } catch (e) { CTX.toast(e.message, "error"); }
    }

    async function runInterfaceCli(i) {
        const p = ports[i], c = $("#sw-content");
        const ta = c.querySelector(".sw-ifcli"), out = c.querySelector("#sw-ifcli-out");
        const cmds = (ta.value || "").trim();
        if (!cmds) { CTX.toast("Saisissez au moins une commande", "warning"); return; }
        if (!confirm("Exécuter sur " + p.name + " ?\n\ninterface " + p.name + "\n" + cmds)) return;
        out.hidden = false; out.textContent = "exécution…";
        try {
            const r = await CTX.api("switches/" + curId + "/ports/cli", { body: { port: p.name, commands: cmds } });
            out.textContent = r.output || "(appliqué, aucune sortie)";
            CTX.toast(p.name + " — commande envoyée (journalisée)", "info");
            loadPortConfig(p.name);
        } catch (e) { out.textContent = "Erreur : " + e.message; CTX.toast(e.message, "error"); }
    }

    // ── Console CLI globale (sans sélection de port) ─────────
    function openCliConsole() {
        const ov = document.createElement("div");
        ov.className = "sw-modal";
        ov.innerHTML = '<div class="sw-modal-box" role="dialog" aria-modal="true" aria-label="Console CLI"><div class="sw-modal-head"><strong>Console CLI — ' +
            esc(model || "switch") + '</strong><button class="btn btn-sm sw-modal-x" type="button" aria-label="Fermer">✕</button></div>' +
            '<textarea class="sw-con-cmd" rows="4" spellcheck="false" placeholder="show ip igmp snooping groups\n— ou une config si « mode config » coché"></textarea>' +
            '<label class="sw-chk"><input type="checkbox" class="sw-con-config ios-toggle"> Mode config (enveloppe dans <code>configure terminal … end</code>)</label>' +
            '<div class="sw-modal-actions"><button class="btn btn-blue sw-con-run" type="button">Exécuter</button>' +
            '<span class="muted">Toute commande est journalisée (utilisateur + commande).</span></div>' +
            '<pre class="sw-cli-out sw-con-out" hidden></pre></div>';
        EL.appendChild(ov);
        const onKey = (e) => {
            if (e.key === "Escape") { close(); return; }
            if (e.key === "Tab") {   // focus-trap : garde le Tab dans la modale
                const f = ov.querySelectorAll('button, textarea, input, select, [href], [tabindex]:not([tabindex="-1"])');
                if (!f.length) return;
                const first = f[0], last = f[f.length - 1];
                if (e.shiftKey && document.activeElement === first) { e.preventDefault(); last.focus(); }
                else if (!e.shiftKey && document.activeElement === last) { e.preventDefault(); first.focus(); }
            }
        };
        const close = () => { document.removeEventListener("keydown", onKey); ov.remove(); };
        document.addEventListener("keydown", onKey);
        ov.querySelector(".sw-modal-x").onclick = close;
        ov.onclick = (e) => { if (e.target === ov) close(); };
        const out = ov.querySelector(".sw-con-out");
        ov.querySelector(".sw-con-run").onclick = async () => {
            const cmds = (ov.querySelector(".sw-con-cmd").value || "").trim();
            if (!cmds) { CTX.toast("Saisissez au moins une commande", "warning"); return; }
            const config = ov.querySelector(".sw-con-config").checked;
            if (!confirm("Exécuter sur " + (model || curId) + " ?\n\n" + cmds)) return;
            out.hidden = false; out.textContent = "exécution…";
            try {
                const r = await CTX.api("switches/" + curId + "/cli", { body: { commands: cmds, config } });
                out.textContent = r.output || "(appliqué, aucune sortie)";
                CTX.toast("Commande envoyée (journalisée)", "info");
            } catch (e) { out.textContent = "Erreur : " + e.message; CTX.toast(e.message, "error"); }
        };
        ov.querySelector(".sw-con-cmd").focus();
    }

    // Mini-modale de saisie dans la charte (remplace prompt() natif). Renvoie Promise<string|null>
    // (null = annulé OU vide). Enter = valider, Échap = annuler, clic hors-boîte = annuler, focus piégé.
    function uiPrompt({ title, label, placeholder = "", initial = "", okLabel = "Enregistrer" }) {
        return new Promise((resolve) => {
            const ov = document.createElement("div");
            ov.className = "sw-modal";
            ov.innerHTML = '<div class="sw-modal-box sw-modal-sm" role="dialog" aria-modal="true" aria-label="' + esc(title) + '">' +
                '<div class="sw-modal-head"><strong>' + esc(title) + '</strong><button class="btn btn-sm sw-modal-x" type="button" aria-label="Fermer">✕</button></div>' +
                (label ? '<label class="sw-prompt-lbl" for="sw-prompt-in">' + esc(label) + "</label>" : "") +
                '<input class="sw-prompt-in" id="sw-prompt-in" type="text" placeholder="' + esc(placeholder) + '">' +
                '<div class="sw-modal-actions"><button class="btn btn-green sw-prompt-ok" type="button">' + esc(okLabel) + "</button>" +
                '<button class="btn sw-prompt-cancel" type="button">Annuler</button></div></div>';
            EL.appendChild(ov);
            const input = ov.querySelector(".sw-prompt-in");
            input.value = initial;
            let done = false;
            const finish = (val) => { if (done) return; done = true; document.removeEventListener("keydown", onKey); ov.remove(); resolve(val); };
            const submit = () => finish(input.value.trim() || null);
            const onKey = (e) => {
                if (e.key === "Escape") { e.preventDefault(); finish(null); return; }
                if (e.key === "Enter") { e.preventDefault(); submit(); return; }
                if (e.key === "Tab") {
                    const f = ov.querySelectorAll('button, input, [tabindex]:not([tabindex="-1"])');
                    if (!f.length) return;
                    const first = f[0], last = f[f.length - 1];
                    if (e.shiftKey && document.activeElement === first) { e.preventDefault(); last.focus(); }
                    else if (!e.shiftKey && document.activeElement === last) { e.preventDefault(); first.focus(); }
                }
            };
            document.addEventListener("keydown", onKey);
            ov.querySelector(".sw-modal-x").onclick = () => finish(null);
            ov.querySelector(".sw-prompt-cancel").onclick = () => finish(null);
            ov.querySelector(".sw-prompt-ok").onclick = submit;
            ov.onclick = (e) => { if (e.target === ov) finish(null); };
            input.focus(); input.select();
        });
    }

    async function setDesc(i, desc) {
        const p = ports[i];
        try { const r = await CTX.api("switches/" + curId + "/ports/desc", { body: { port: p.name, description: desc } });
            p.desc = r.desc; CTX.toast(p.name + " — description mise à jour" + nonEnregistre(r), r.volatile ? "warning" : "info"); loadPortConfig(p.name); }
        catch (e) { CTX.toast(e.message, "error"); }
    }
    async function applyPtp(i) {
        const p = ports[i], c = $("#sw-content");
        const cfg = {
            enabled: c.querySelector(".sw-ptp-on").checked,
            profile: c.querySelector(".sw-ptp-prof") ? c.querySelector(".sw-ptp-prof").value : "",
            sync: c.querySelector(".sw-ptp-sync").value,
            announce: c.querySelector(".sw-ptp-ann").value,
            delayreq: c.querySelector(".sw-ptp-dly").value,
        };
        if (!confirm("Appliquer la config PTP sur " + p.name + " ?\nprofil " + (cfg.profile || "default") +
            " · sync " + cfg.sync + " · announce " + cfg.announce + " · delay-req " + cfg.delayreq)) return;
        try { await CTX.api("switches/" + curId + "/ptp/cfg", { body: { port: p.name, cfg } });
            p.ptp = cfg.enabled; CTX.toast(p.name + " — PTP appliqué", "info"); loadPortConfig(p.name); }
        catch (e) { CTX.toast(e.message, "error"); }
    }
    async function loadPortConfig(name) {
        const pre = $("#sw-pcfg"); if (!pre) return;
        try {
            const r = await CTX.api("switches/" + curId + "/ports/config?port=" + encodeURIComponent(name));
            pre.textContent = r.config || "(vide)";
            const pt = parsePtp(r.config || ""), c = $("#sw-content"), on = c.querySelector(".sw-ptp-on");
            if (on && document.activeElement !== on) {
                on.checked = pt.enabled;
                const set = (sel, v) => { const el = c.querySelector(sel); if (el && document.activeElement !== el) el.value = v; };
                set(".sw-ptp-sync", pt.sync); set(".sw-ptp-ann", pt.announce); set(".sw-ptp-dly", pt.delayreq);
                if (pt.profile) set(".sw-ptp-prof", pt.profile);
            }
        } catch (e) { pre.textContent = "Erreur : " + e.message; }
    }

    // Une écriture SNMP ne vit que dans la configuration COURANTE : aucune MIB normalisée ne
    // l'enregistre. Le dire à CHAQUE geste, pas une fois dans une notice qu'on ne relit pas.
    const nonEnregistre = (r) => (r && r.volatile) ? " — non enregistré : perdu au redémarrage du switch" : "";

    async function toggleAdmin(i) {
        const p = ports[i];
        try { const r = await CTX.api("switches/" + curId + "/ports/admin", { body: { port: p.name, enabled: !p.enabled } });
            Object.assign(p, r); renderPortsTab(); CTX.toast(p.name + (p.enabled ? " activé" : " désactivé") + nonEnregistre(r), r.volatile ? "warning" : "info"); }
        catch (e) { CTX.toast(e.message, "error"); }
    }
    async function setVlan(i, vlan) {
        const p = ports[i]; const v = parseInt(vlan); if (isNaN(v)) return;
        try { const r = await CTX.api("switches/" + curId + "/ports/vlan", { body: { port: p.name, vlan: v } });
            p.vlan = r.vlan; renderPortsTab(); CTX.toast(p.name + " → VLAN " + r.vlan, "info"); }
        catch (e) { CTX.toast(e.message, "error"); loadCurrent(); }
    }

    async function setSpeed(i, auto, speed) {
        const p = ports[i];
        // Forcer un débit coupe le lien le temps qu'il se rétablisse — et s'il ne se rétablit
        // pas, on perd la main sur le port. Sur celui qui porte l'administration, la perte est
        // définitive sans accès physique : on le dit avant, pas après.
        const lib = ((p.speed_options || []).find((o) => o.value === speed) || {}).label || speed;
        if (!auto && !confirm("Forcer " + p.name + " en « " + lib +
                " » ?\n\nLe lien va tomber puis se rétablir. Si l'équipement d'en face ne " +
                "sait pas tenir ce mode, le port restera muet — et s'il porte l'administration " +
                "de ce switch, vous en perdrez la main.")) return;
        try {
            const r = await CTX.api("switches/" + curId + "/ports/speed",
                                    { body: { port: p.name, auto: !!auto, speed: auto ? null : speed } });
            p.auto_neg = r.auto_neg;
            CTX.toast(p.name + (r.auto_neg ? " → auto-négociation" : " → " + lib), "info");
            loadCurrent();       // le débit constaté ne se connaît qu'après relecture
        } catch (e) { CTX.toast(e.message, "error"); loadCurrent(); }
    }

    // ── Trunk : rend le port membre tagué des VLAN cochés (mgmt toujours inclus côté serveur) ──
    async function loadTrunkPanel(i) {
        const p = ports[i], panel = $("#sw-content .sw-trunk-panel");
        if (!panel) return;
        panel.hidden = false; panel.innerHTML = '<span class="meta">chargement des VLAN…</span>';
        let vlans = [];
        try { vlans = (await CTX.api("switches/" + curId + "/vlans")).vlans || []; }
        catch (e) { panel.innerHTML = '<span class="meta">Erreur : ' + esc(e.message) + "</span>"; return; }
        if (!vlans.length) { panel.innerHTML = '<span class="meta">Aucun VLAN défini sur ce switch (créez-les d\'abord).</span>'; return; }
        panel.innerHTML =
            '<div class="sw-trunk-vlans">' + vlans.map((v) =>
                '<label class="sw-chk"><input type="checkbox" class="trunk-vid" value="' + v.vid + '"' +
                ((v.members || []).indexOf(portIndex(p)) >= 0 ? " checked" : "") + "> " + v.vid +
                (v.name ? ' · ' + esc(v.name) : "") + "</label>").join("") + "</div>" +
            '<label class="sw-chk" style="margin-top:8px">Mode <select class="trunk-mode">' +
            '<option value="strict">strict (recommandé)</option><option value="optional">optional</option>' +
            '<option value="enabled">enabled</option></select></label>' +
            '<button class="btn btn-blue sw-trunk-apply" type="button" style="margin-top:8px;width:100%">Appliquer le trunk sur ' + esc(p.name) + "</button>";
        panel.querySelector(".sw-trunk-apply").onclick = () => {
            const vids = [...panel.querySelectorAll(".trunk-vid:checked")].map((x) => parseInt(x.value));
            const mode = panel.querySelector(".trunk-mode").value;
            if (!confirm("Configurer " + p.name + " en TRUNK ?\n\nVLAN tagués : " + (vids.join(", ") || "(aucun)") +
                " + le VLAN de management (toujours inclus)\nMode : " + mode +
                "\n\n⚠ La config d'accès actuelle du port sera remplacée.")) return;
            setTrunk(i, vids, mode);
        };
    }
    async function setTrunk(i, vids, mode) {
        const p = ports[i];
        try { const r = await CTX.api("switches/" + curId + "/ports/trunk", { body: { port: p.name, vlans: vids, mode: mode } });
            CTX.toast(p.name + " → trunk : VLAN " + (r.trunk || []).join(", "), "info"); loadCurrent({ fresh: true }); }
        catch (e) { CTX.toast(e.message, "error"); }
    }

    // ── PTP ──────────────────────────────────────────────────
    async function renderPTP() {
        $("#sw-content").innerHTML = '<div class="meta">Lecture PTP…</div>';
        let d;
        try { d = await CTX.api("switches/" + curId + "/ptp"); }
        catch (e) { $("#sw-content").innerHTML = '<div class="sw-empty">Erreur : ' + esc(e.message) + "</div>"; return; }
        if (!d.supported) { $("#sw-content").innerHTML = '<div class="sw-empty">PTP non disponible sur ce switch.</div>'; return; }
        const c = d.clock || {}, gm = d.grandmaster || {};
        const kv = (k, v, cls) => '<div class="kv"><span class="k">' + esc(k) + '</span><span class="v' +
            (cls ? " " + cls : "") + '">' + esc(v == null || v === "" ? "—" : v) + "</span></div>";
        const ns = (v) => v == null || v === "" ? "—" : esc(v) + " ns";
        const locked = /lock/i.test(c.state || "");
        // ── Carte Horloge locale ──
        const clockCard = '<div class="sw-card-title">Horloge locale (show ptp clock)</div><div class="sw-clock">' +
            '<div class="kv"><span class="k">État</span><span class="v ' + (locked ? "sw-ptp-locked" : "sw-ptp-unlocked") + '">' + esc(c.state) + "</span></div>" +
            kv("Type", c.type) + kv("Domaine", c.domain) +
            kv("Priorité 1 / 2", (c.priority1 != null ? c.priority1 + " / " + c.priority2 : null)) +
            kv("Offset / maître", ns(c.offset_ns)) + kv("Mean path delay", ns(c.mpd_ns)) +
            kv("Steps removed", c.steps_removed) + kv("Encapsulation", c.encap) +
            kv("Source", c.src_ip) + kv("Heure locale", c.local_time) + "</div>";
        // ── Carte Grandmaster ──
        const gmCard = (gm.gm_id || gm.parent_ip) ? '<div class="sw-card-title">Grandmaster (show ptp parent)</div><div class="sw-clock">' +
            kv("GM identity", gm.gm_id) + kv("IP parent", gm.parent_ip) +
            kv("Classe", gm.gm_class) + kv("Précision", gm.gm_accuracy) +
            kv("Priorité 1 / 2", (gm.gm_priority1 != null ? gm.gm_priority1 + " / " + gm.gm_priority2 : null)) + "</div>" : "";
        // ── Tableau interfaces (jointure avec les états/débits des ports) ──
        const pk = (n) => (n || "").replace(/[^\d/]/g, "");           // "Ethernet1/1" → "1/1"
        const byKey = {}; (ports || []).forEach((p) => { byKey[pk(p.name)] = p; });
        const rows = (d.ports || []).map((pp) => {
            const base = byKey[pk(pp.name)] || {};
            const stTxt = base.name ? (base.enabled === false ? "admin-off" : (base.link === "up" ? "actif" : "down")) : "—";
            const stCls = base.name ? portState(base) : "";
            const fmtIv = (v) => v == null || v === "" ? "—" : esc(v);
            return "<tr><td>" + esc(pp.name) + "</td><td>" + esc(base.desc || "—") + "</td>" +
                '<td><span class="sw-dot ' + stCls + '"></span>' + stTxt + "</td>" +
                "<td>" + esc(base.speed ? gbps(base.speed) : "—") + "</td>" +
                "<td>" + esc(pp.role || "—") + "</td>" +
                "<td>" + esc(pp.profile || "—") + "</td>" +
                "<td>" + fmtIv(pp.sync) + "</td><td>" + fmtIv(pp.announce) + "</td><td>" + fmtIv(pp.delayreq) + "</td>" +
                '<td><button class="btn btn-sm sw-btn" data-name="' + esc(pp.name) + '" data-on="' + (pp.enabled ? "1" : "0") + '">' +
                (pp.enabled ? "Désactiver" : "Activer") + "</button></td></tr>";
        }).join("");
        $("#sw-content").innerHTML = clockCard + gmCard +
            '<div class="sw-card-title" style="margin-top:14px">Interfaces PTP</div>' +
            '<table class="sw-tbl"><thead><tr><th>Interface</th><th>Description</th><th>Statut</th><th>Débit</th>' +
            "<th>Rôle</th><th>Profil</th><th>Sync</th><th>Announce</th><th>Delay-req</th><th></th></tr></thead><tbody>" +
            (rows || '<tr><td colspan="10" class="sw-empty">Aucun port PTP.</td></tr>') + "</tbody></table>" +
            '<div class="muted" style="margin-top:6px">Réglage fin (profil + intervalles) : onglet Ports → sélectionner l\'interface → carte PTP.</div>';
        $("#sw-content").querySelectorAll(".sw-btn").forEach((b) => b.onclick = async () => {
            try { await CTX.api("switches/" + curId + "/ptp/port", { body: { port: b.dataset.name, enabled: b.dataset.on !== "1" } });
                renderPTP(); } catch (e) { CTX.toast(e.message, "error"); }
        });
    }

    // ── Onglet Horloge : régler l'heure du switch (local / NTP / PTP) ─────────
    // Principe WYSIWYG : on affiche TOUJOURS les commandes NX-OS réelles (via /clock/preview,
    // identiques à ce qui sera exécuté) avant l'application, pour comprendre ce qui se passe.
    async function renderClock() {
        $("#sw-content").innerHTML = '<div class="meta">Lecture de l\'horloge…</div>';
        let d;
        try { d = await CTX.api("switches/" + curId + "/clock"); }
        catch (e) { $("#sw-content").innerHTML = '<div class="sw-empty">Erreur : ' + esc(e.message) + "</div>"; return; }
        if (d && d.supported === false) { $("#sw-content").innerHTML = '<div class="sw-empty">Horloge non gérée sur ce switch.</div>'; return; }
        const kv = (k, v) => '<div class="kv"><span class="k">' + esc(k) + '</span><span class="v">' +
            esc(v == null || v === "" ? "—" : v) + "</span></div>";
        const peersRows = (d.peers || []).map((p) =>
            "<tr><td>" + (p.synced ? '<span class="sw-dot sw-on"></span>' : '<span class="sw-dot"></span>') +
            esc(p.remote || "—") + "</td><td>" + esc(p.vrf || "—") + "</td><td>" + esc(p.stratum == null ? "—" : p.stratum) +
            "</td><td>" + esc(p.reach == null ? "—" : p.reach) + "</td><td>" + esc(p.delay == null ? "—" : p.delay) + "</td></tr>").join("");
        const stateCard = '<div class="sw-card-title">État courant</div><div class="sw-clock">' +
            kv("Heure (show clock)", d.time) + kv("Fuseau", d.timezone) +
            kv("Serveurs NTP", (d.ntp_servers || []).join(", ")) + kv("Source NTP", d.ntp_source) + "</div>" +
            ((d.peers || []).length ? '<table class="sw-tbl" style="margin-top:8px"><thead><tr><th>Pair NTP</th><th>VRF</th>' +
                "<th>Stratum</th><th>Reach</th><th>Delay</th></tr></thead><tbody>" + peersRows + "</tbody></table>" +
                '<div class="muted" style="margin-top:4px">● vert = pair synchronisé (« * » dans show ntp peer-status).</div>' : "");
        // Date/heure du navigateur pré-remplie pour le mode local (AAAA-MM-JJTHH:MM).
        const now = new Date(), pad = (n) => String(n).padStart(2, "0");
        const nowLocal = now.getFullYear() + "-" + pad(now.getMonth() + 1) + "-" + pad(now.getDate()) +
            "T" + pad(now.getHours()) + ":" + pad(now.getMinutes());
        const form = '<div class="sw-card-title" style="margin-top:14px">Régler l\'heure</div>' +
            '<div class="sw-clock-form">' +
            '<div class="sw-clk-modes">' +
            '<label><input type="radio" name="clk-mode" value="local"> Horloge locale (manuelle)</label>' +
            '<label><input type="radio" name="clk-mode" value="ntp" checked> NTP (serveur)</label>' +
            '<label><input type="radio" name="clk-mode" value="ptp"> PTP</label>' +
            "</div>" +
            // Fuseau — commun aux 3 modes (un switch n'a qu'un fuseau).
            '<fieldset class="sw-clk-fs"><legend>Fuseau (commun aux 3 modes)</legend>' +
            '<div class="sw-clk-grid">' +
            '<label>Nom</label><input id="clk-tz" type="text" value="CET" placeholder="CET" style="width:90px">' +
            '<label>Décalage h / min</label><span class="f-inline"><input id="clk-tzh" type="number" value="1" style="width:64px">' +
            '<input id="clk-tzm" type="number" value="0" style="width:64px"></span>' +
            '<label>Heure d\'été (UE)</label><label class="sw-chk"><input id="clk-dst" type="checkbox" class="ios-toggle" checked> ' +
            'activée <input id="clk-dstn" type="text" value="CEST" style="width:80px;margin-left:8px"></label>' +
            "</div></fieldset>" +
            // Mode local
            '<fieldset class="sw-clk-fs sw-clk-local" hidden><legend>Horloge locale</legend>' +
            '<div class="sw-clk-grid"><label>Date &amp; heure</label>' +
            '<span class="f-inline"><input id="clk-dt" type="datetime-local" step="1" value="' + nowLocal + '">' +
            '<button class="btn btn-sm" id="clk-now" type="button" title="Reprendre l\'heure du navigateur">Maintenant</button></span>' +
            '</div><div class="sw-cli-note muted">clock set est une commande EXEC (hors « configure terminal »).</div></fieldset>' +
            // Mode NTP
            '<fieldset class="sw-clk-fs sw-clk-ntp"><legend>NTP</legend>' +
            '<div class="sw-clk-grid">' +
            '<label>Serveur</label><input id="clk-srv" type="text" placeholder="10.0.0.1">' +
            '<label>VRF</label><select id="clk-vrf"><option value="management" selected>management (mgmt0 / OOB)</option>' +
            '<option value="default">default (ports data)</option><option value="">— (aucune)</option></select>' +
            '<label>Source-interface</label><input id="clk-src" type="text" placeholder="mgmt0 (optionnel)">' +
            '<label>Préféré</label><label class="sw-chk"><input id="clk-pref" type="checkbox" class="ios-toggle"> prefer</label>' +
            "</div></fieldset>" +
            // Mode PTP
            '<fieldset class="sw-clk-fs sw-clk-ptp" hidden><legend>PTP</legend>' +
            '<div class="muted">Le PTP ne règle pas l\'horloge <em>système</em> (logs/CLI) : il discipline l\'horloge ' +
            'PTP du fabric média. Seul le fuseau système est appliqué ici ; la config PTP se fait dans l\'onglet ' +
            '<a href="#" id="clk-goptp">PTP</a>' + (d.ptp_supported ? "" : " (non détecté sur ce switch)") + ".</div></fieldset>" +
            '<div class="sw-clk-actions"><button class="btn" id="clk-preview" type="button">Aperçu des commandes</button>' +
            '<button class="btn btn-green" id="clk-apply" type="button">Appliquer</button></div>' +
            '<div class="sw-cli-sub" style="margin-top:8px">Commandes envoyées au switch (WYSIWYG)</div>' +
            '<pre class="sw-cli-out" id="clk-cmds">— (renseignez les champs puis « Aperçu »)</pre>' +
            "</div>";
        $("#sw-content").innerHTML = stateCard + form;
        const c = $("#sw-content");
        const mode = () => (c.querySelector('input[name="clk-mode"]:checked') || {}).value || "ntp";
        const gather = () => ({
            mode: mode(),
            params: {
                timezone: { name: c.querySelector("#clk-tz").value.trim(),
                    offset_h: c.querySelector("#clk-tzh").value, offset_m: c.querySelector("#clk-tzm").value,
                    dst: c.querySelector("#clk-dst").checked, dst_name: c.querySelector("#clk-dstn").value.trim() },
                datetime: c.querySelector("#clk-dt").value,
                server: c.querySelector("#clk-srv").value.trim(), vrf: c.querySelector("#clk-vrf").value,
                source_interface: c.querySelector("#clk-src").value.trim(), prefer: c.querySelector("#clk-pref").checked,
            },
        });
        const syncMode = () => {
            const m = mode();
            c.querySelector(".sw-clk-local").hidden = m !== "local";
            c.querySelector(".sw-clk-ntp").hidden = m !== "ntp";
            c.querySelector(".sw-clk-ptp").hidden = m !== "ptp";
        };
        const preview = async () => {
            try { const r = await CTX.api("switches/" + curId + "/clock/preview", { body: gather() });
                const cmds = r.commands || [];
                c.querySelector("#clk-cmds").textContent = cmds.length ? cmds.join("\n") : "(aucune commande — rien à appliquer)";
            } catch (e) { c.querySelector("#clk-cmds").textContent = "⚠ " + e.message; }
        };
        c.querySelectorAll('input[name="clk-mode"]').forEach((r) => r.onchange = () => { syncMode(); preview(); });
        c.querySelectorAll(".sw-clock-form input, .sw-clock-form select").forEach((el) =>
            el.addEventListener("change", preview));
        c.querySelector("#clk-now").onclick = () => { c.querySelector("#clk-dt").value = nowLocal; preview(); };
        c.querySelector("#clk-preview").onclick = preview;
        c.querySelector("#clk-goptp").onclick = (e) => { e.preventDefault(); tab = "ptp"; renderTabs(); renderTab(); };
        c.querySelector("#clk-apply").onclick = async () => {
            const g = gather();
            let cmds;
            try { cmds = (await CTX.api("switches/" + curId + "/clock/preview", { body: g })).commands || []; }
            catch (e) { CTX.toast(e.message, "error"); return; }
            if (!cmds.length) { CTX.toast("Aucune commande à appliquer.", "info"); return; }
            if (!confirm("Appliquer cette séquence sur le switch ?\n\n" + cmds.join("\n"))) return;
            try { const r = await CTX.api("switches/" + curId + "/clock/apply", { body: g });
                c.querySelector("#clk-cmds").textContent = r.output || (r.commands || []).join("\n");
                CTX.toast("Horloge appliquée", "info");
                setTimeout(renderClock, 600);   // relit l'état (show clock / peer-status)
            } catch (e) { CTX.toast(e.message, "error"); }
        };
        syncMode(); preview();
    }

    // ── PoE (uniquement si supporté) ─────────────────────────
    async function renderPoE() {
        $("#sw-content").innerHTML = '<div class="meta">Lecture PoE…</div>';
        let d;
        try { d = await CTX.api("switches/" + curId + "/poe"); }
        catch (e) { $("#sw-content").innerHTML = '<div class="sw-empty">Erreur : ' + esc(e.message) + "</div>"; return; }
        if (!d.supported) { $("#sw-content").innerHTML = '<div class="sw-empty">Ce switch ne gère pas le PoE.</div>'; return; }
        const w = !!d.writable;
        const rows = (d.ports || []).map((p, i) =>
            "<tr><td>" + esc(p.name) + "</td><td>" + esc(p.state || "—") + "</td><td>" + esc(p.watts || "—") + "</td>" +
            (w ? '<td><button type="button" class="btn btn-sm sw-poe-tg" data-i="' + i + '">' +
                 (p.admin === "off" ? "Activer" : "Couper") + "</button></td>" : "") + "</tr>").join("");
        $("#sw-content").innerHTML =
            (w ? '<div class="sw-hint sw-volatile">Commande PoE par SNMP : non enregistrée sur le switch — un redémarrage rétablit l\'état sauvegardé.</div>' : "") +
            '<table class="sw-tbl"><thead><tr><th>Interface</th><th>État</th><th>Watts</th>' + (w ? "<th></th>" : "") + "</tr></thead><tbody>" +
            (rows || '<tr><td colspan="' + (w ? 4 : 3) + '" class="sw-empty">—</td></tr>') + "</tbody></table>";
        $("#sw-content").querySelectorAll(".sw-poe-tg").forEach((b) => b.onclick = async () => {
            const p = d.ports[Number(b.dataset.i)], on = p.admin === "off";
            // Couper le PoE éteint l'appareil au bout du câble (caméra, point d'accès, intercom) :
            // on demande, et on nomme ce qui va s'éteindre quand l'agent le dit.
            if (!on && !confirm("Couper l'alimentation PoE de " + p.name + (p.device && p.device !== "n/a" ? " (" + p.device + ")" : "") +
                                " ? L'appareil branché s'éteindra.")) return;
            b.disabled = true;
            try {
                const r = await CTX.api("switches/" + curId + "/poe/port", { body: { port: p.name, enabled: on } });
                CTX.toast(p.name + " — PoE " + (on ? "activé" : "coupé") + nonEnregistre(r), "warning");
                renderPoE();
            } catch (e) { CTX.toast(e.message, "error"); b.disabled = false; }
        });
    }

    // ── Recette des pilotes ──────────────────────────────────
    // Faire valider sur le terrain ce qui a été écrit sans matériel. Deux objets : la CAPTURE
    // (ce que le vrai switch répond, et ce que le pilote en comprend — c'est elle qui permet de
    // corriger un parseur à distance) et les TESTS (geste, attendu, verdict, commentaire). La
    // version de l'outil est notée avec chaque verdict : un test corrigé depuis repasse « à refaire ».
    const RC_STATUT = { a_faire: "À faire", ok: "OK", ko: "KO", bloque: "Bloqué" };
    let rcTesteur = "", rcTimer = null, rcOuverte = null;

    async function rcQui() {
        if (rcTesteur) return rcTesteur;
        try { const v = localStorage.getItem("sw-recette-testeur"); if (v) return (rcTesteur = v); } catch (e) { /* stockage indisponible */ }
        try {
            const r = await fetch("/api/me", { credentials: "same-origin" });
            if (r.ok) { const m = await r.json(); rcTesteur = ((m.prenom || "") + " " + (m.nom || "")).trim() || m.username || ""; }
        } catch (e) { /* hors ligne : le champ reste à remplir */ }
        return rcTesteur;
    }

    async function showRecette() {
        view = "recette"; stopPolling(); selPort = null; $("#sw-tabs").hidden = true;
        clearTimeout(rcTimer);
        const c = $("#sw-content");
        if (!c.querySelector(".rc")) c.innerHTML = '<div class="meta">Chargement de la recette…</div>';
        let d;
        try { d = await CTX.api("recette"); if (!switches.length) switches = await CTX.api("switches"); }
        catch (e) { c.innerHTML = '<div class="sw-empty">Erreur : ' + esc(e.message) + "</div>"; return; }
        const qui = await rcQui();
        const opts = switches.slice().sort((a, b) => (a.name || "").localeCompare(b.name || ""))
            .map((s) => '<option value="' + esc(s.id) + '">' + esc(s.name) + " — " + esc(vlabel(s.transport)) + "</option>").join("");
        const caps = (d.captures || []).map((k) => {
            const st = k.statut === "en_cours" ? '<span class="rc-pill rc-encours">en cours…</span>'
                : k.statut === "echec" ? '<span class="rc-pill rc-ko">échec</span>'
                : (k.erreurs ? '<span class="rc-pill rc-bloque">' + k.erreurs + " erreur(s)</span>" : '<span class="rc-pill rc-ok">complète</span>');
            return "<tr><td>" + esc((k.debut || "").replace("T", " ")) + "</td><td>" + esc(k.switch) +
                "</td><td>" + esc(vlabel(k.transport)) + "</td><td>" + esc(k.version) + "</td><td>" + esc(k.testeur || "—") +
                "</td><td>" + st + '</td><td class="rc-act">' +
                (k.statut === "en_cours" ? "" : '<button type="button" class="btn btn-sm rc-voir" data-id="' + esc(k.id) + '">Voir</button> ' +
                 '<button type="button" class="btn btn-sm rc-suppr" data-id="' + esc(k.id) + '" title="Supprimer la capture">✕</button>') +
                "</td></tr>";
        }).join("");
        const groupes = (d.groupes || []).map((g) => {
            const n = g.tests.length, faits = g.tests.filter((t) => t.resultat && t.resultat.statut && t.resultat.statut !== "a_faire" && !t.a_refaire);
            const ok = faits.filter((t) => t.resultat.statut === "ok").length, ko = faits.filter((t) => t.resultat.statut === "ko").length;
            return '<details class="rc-groupe"' + (faits.length < n ? " open" : "") + "><summary><b>" + esc(g.groupe) + "</b>" +
                '<span class="rc-prog">' + faits.length + "/" + n + " testés · " + ok + " OK" + (ko ? " · " + ko + " KO" : "") + "</span></summary>" +
                g.tests.map((t) => rcCarte(t, d.version)).join("") + "</details>";
        }).join("");
        c.innerHTML = '<div class="rc">' +
            '<div class="rc-tete"><h3>Recette des pilotes</h3><span class="muted">Pilotage de switch ' + esc(d.version) + "</span>" +
            '<label class="rc-qui">Testeur <input type="text" id="rc-testeur" value="' + esc(qui) + '" placeholder="votre nom"></label></div>' +
            '<section class="rc-bloc"><h4>Captures</h4>' +
            '<p class="sw-hint">Lance toutes les <b>lectures</b> du pilote sur un switch et garde ce qu\'il a répondu, mots de passe masqués. ' +
            "Aucune écriture : c'est ce que fait l'ouverture du switch, en plus détaillé. À lancer à chaque nouveau switch, et après chaque mise à jour de l'outil.</p>" +
            '<div class="rc-lancer"><select id="rc-sw">' + opts + '</select><button type="button" class="btn btn-green" id="rc-go">Capturer</button></div>' +
            (caps ? '<table class="sw-tbl rc-caps"><thead><tr><th>Date</th><th>Switch</th><th>Pilote</th><th>Version</th><th>Testeur</th><th>État</th><th></th></tr></thead><tbody>' + caps + "</tbody></table>"
                  : '<div class="sw-empty">Aucune capture pour l\'instant.</div>') +
            '<div id="rc-capture"></div></section>' +
            '<section class="rc-bloc"><h4>Tests</h4>' + groupes + "</section></div>";

        const champ = $("#rc-testeur");
        champ.onchange = () => { rcTesteur = champ.value.trim(); try { localStorage.setItem("sw-recette-testeur", rcTesteur); } catch (e) { /* ignoré */ } };
        $("#rc-go").onclick = async () => {
            const id = $("#rc-sw").value; if (!id) return;
            $("#rc-go").disabled = true;
            try { await CTX.api("switches/" + id + "/recette/capture", { body: { testeur: champ.value.trim() } });
                  CTX.toast("Capture lancée — elle se poursuit en arrière-plan.", "info"); }
            catch (e) { CTX.toast(e.message, "error"); }
            showRecette();
        };
        c.querySelectorAll(".rc-voir").forEach((b) => b.onclick = () => rcVoir(b.dataset.id));
        c.querySelectorAll(".rc-suppr").forEach((b) => b.onclick = async () => {
            if (!confirm("Supprimer cette capture ?")) return;
            try { await CTX.api("recette/captures/" + b.dataset.id, { method: "DELETE" }); if (rcOuverte === b.dataset.id) rcOuverte = null; showRecette(); }
            catch (e) { CTX.toast(e.message, "error"); }
        });
        c.querySelectorAll(".rc-test").forEach((el) => {
            el.querySelector(".rc-save").onclick = async () => {
                const body = { statut: el.querySelector(".rc-statut").value, commentaire: el.querySelector(".rc-com").value,
                               testeur: champ.value.trim() };
                if (!body.testeur) { CTX.toast("Indiquez votre nom dans « Testeur » : le verdict doit être signé.", "warning"); champ.focus(); return; }
                try { await CTX.api("recette/tests/" + el.dataset.id, { body: body }); CTX.toast("Verdict enregistré.", "info"); showRecette(); }
                catch (e) { CTX.toast(e.message, "error"); }
            };
        });
        if (rcOuverte) rcVoir(rcOuverte);
        // Une capture en cours : on revient voir, tant que l'écran est affiché.
        if ((d.captures || []).some((k) => k.statut === "en_cours"))
            rcTimer = setTimeout(() => { if (view === "recette") showRecette(); }, 3000);
    }

    function rcCarte(t, version) {
        const r = t.resultat || {}, st = t.a_refaire ? "a_faire" : (r.statut || "a_faire");
        const meta = r.date ? '<div class="rc-meta">' + esc(RC_STATUT[r.statut] || r.statut) + " — " + esc(r.testeur || "?") + ", " +
            esc((r.date || "").replace("T", " ")) + ", version " + esc(r.version || "?") +
            (t.a_refaire ? ' <span class="rc-pill rc-bloque">à refaire : corrigé depuis</span>' : "") + "</div>" : "";
        return '<div class="rc-test rc-st-' + esc(st) + '" data-id="' + esc(t.id) + '">' +
            '<div class="rc-titre"><span class="sw-tag">' + esc(t.nature) + "</span> " + esc(t.titre) + "</div>" +
            "<ol>" + (t.etapes || []).map((e) => "<li>" + esc(e) + "</li>").join("") + "</ol>" +
            '<div class="rc-attendu"><b>Attendu :</b> ' + esc(t.attendu) + "</div>" +
            '<div class="rc-saisie"><select class="rc-statut">' +
            Object.keys(RC_STATUT).map((k) => '<option value="' + k + '"' + (k === st ? " selected" : "") + ">" + RC_STATUT[k] + "</option>").join("") +
            '</select><textarea class="rc-com" rows="2" placeholder="Ce que vous avez constaté — message d\'erreur exact si KO">' + esc(t.a_refaire ? "" : (r.commentaire || "")) +
            '</textarea><button type="button" class="btn btn-sm rc-save">Enregistrer</button></div>' + meta + "</div>";
    }

    async function rcVoir(id) {
        rcOuverte = id;
        const box = $("#rc-capture"); if (!box) return;
        let k;
        try { k = await CTX.api("recette/captures/" + id); }
        catch (e) { box.innerHTML = '<div class="sw-empty">Erreur : ' + esc(e.message) + "</div>"; return; }
        const items = (k.journal || []).map((j) =>
            '<details class="rc-item' + (j.erreur ? " rc-err" : "") + '"><summary><span class="sw-tag">' + (j.type === "brut" ? "réponse" : "interprété") +
            "</span> <code>" + esc(j.commande) + "</code>" + (j.ms != null ? ' <span class="muted">' + j.ms + " ms</span>" : "") +
            (j.erreur ? ' <span class="rc-pill rc-ko">erreur</span>' : "") + "</summary>" +
            (j.erreur ? '<pre class="rc-pre">' + esc(j.erreur) + "</pre>" : "") +
            (j.sortie ? '<pre class="rc-pre">' + esc(j.sortie) + "</pre>" : "") + "</details>").join("");
        box.innerHTML = '<div class="rc-vue"><div class="rc-vue-tete"><b>' + esc(k.switch) + "</b> · " + esc((k.debut || "").replace("T", " ")) +
            " · version " + esc(k.version) +
            ' <button type="button" class="btn btn-sm" id="rc-dl">Télécharger</button> <button type="button" class="btn btn-sm" id="rc-fermer">Fermer</button></div>' +
            items + "</div>";
        $("#rc-fermer").onclick = () => { rcOuverte = null; box.innerHTML = ""; };
        $("#rc-dl").onclick = () => {
            const url = URL.createObjectURL(new Blob([JSON.stringify(k, null, 1)], { type: "application/json" }));
            const a = document.createElement("a"); a.href = url; a.download = "capture-" + k.id + ".json"; a.click();
            setTimeout(() => URL.revokeObjectURL(url), 1000);
        };
    }

    // ── Montage ──────────────────────────────────────────────
    function mount(el, ctx) {
        EL = el; CTX = ctx; switches = []; curId = null; tab = "ports"; ports = []; view = "dashboard";
        $("#sw-select").onchange = (e) => openSwitch(e.target.value);
        $("#sw-host-copy").onclick = () => {
            const s = cur();
            if (!s || !s.host) return;
            navigator.clipboard.writeText(s.host).then(
                () => CTX.toast("Adresse copiée : " + s.host, "info"),
                () => CTX.toast("Copie refusée par le navigateur.", "error"));
        };
        $("#sw-home").onclick = showDashboard;
        $("#sw-add").onclick = () => showForm("add");
        $("#sw-models").onclick = () => { setActiveTool("sw-models"); showModels(); };
        $("#sw-templates").onclick = () => { setActiveTool("sw-templates"); showTemplates(); };
        $("#sw-plans").onclick = showPortPlans;
        $("#sw-drift").onclick = () => { setActiveTool("sw-drift"); showDrift(); };
        $("#sw-nbports").onclick = () => { setActiveTool("sw-nbports"); showNetboxPorts(); };
        $("#sw-connected").onclick = () => { setActiveTool("sw-connected"); showConnected(); };
        $("#sw-slots").onclick = () => { setActiveTool("sw-slots"); showSlots(); };
        $("#sw-recette").onclick = () => { setActiveTool("sw-recette"); showRecette(); };
        $("#sw-topo").onclick = () => { setActiveTool("sw-topo"); showTopology(); };
        $("#sw-events").onclick = () => { setActiveTool("sw-events"); showSupervision(); };
        $("#sw-export").onclick = () => { closeMenus(); exportInventory(); };
        $("#sw-import").onclick = () => { closeMenus(); importInventory(); };
        $("#sw-terrain").onclick = showTerrain;
        $("#sw-discover").onclick = showDiscover;
        wireMenus();
        sonderDecouverte();      // avant que quiconque n'ouvre le menu
        $("#sw-edit").onclick = () => showForm("edit");
        $("#sw-del").onclick = delSwitch;
        $("#sw-test").onclick = testSwitch;
        if ($("#sw-mgmt")) $("#sw-mgmt").onclick = showMgmtAddress;
        $("#f-save").onclick = () => saveForm(false);
        $("#f-save-new").onclick = () => saveForm(true);
        $("#f-cancel").onclick = hideForm;
        $("#f-transport").onchange = onTransportChange;
        $("#f-name").oninput = majCodePropose;
        $("#f-swp08").oninput = () => { codeTouche = true; };
        $("#f-scheme").onchange = () => { schemeTouched = true; syncSchemePort(); };
        $("#f-opt-toggle").onclick = toggleOptional;
        document.addEventListener("keydown", onShortcut);
        applyStaticI18n();          // traduit les libellés statiques tagués data-i18n
        loadSwitches();
    }
    function unmount() { stopPolling(); document.removeEventListener("keydown", onShortcut); EL = null; CTX = null; }

    return { mount, unmount };
})();
