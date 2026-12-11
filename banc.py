import calendar, csv, json, re, subprocess, sys, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

SWITCHS = {
    "SW1": ("10.0.0.1", ["Te1/1/1", "Te1/1/2"]),
    "SW2": ("10.0.0.2", ["Te1/1/1", "Te1/1/2"]),
}
MDP_AUTH = "xxxxxxxx"
MDP_PRIV = "xxxxxxxx"
SECONDES = 1
PORT_WEB = 8080

sys.path.insert(0, "automation/trex_control_plane/interactive")
from trex.stl.api import STLClient, STLStream, STLPktBuilder, STLTXCont, Ether, IP, UDP

IF, IFX, ENT, CAP = "1.3.6.1.2.1.2.2.1.", "1.3.6.1.2.1.31.1.1.1.", "1.3.6.1.2.1.47.1.1.1.1.", "1.3.6.1.4.1.9.9.91.1.1.1.1."
COMPTEURS = {"etat": IF + "8.", "vitesse_mbps": IFX + "15.", "crc": "1.3.6.1.2.1.10.7.2.1.3.",
             "erreurs_rx": IF + "14.", "erreurs_tx": IF + "20.", "rejets_rx": IF + "13.", "rejets_tx": IF + "19.",
             "octets_rx": IFX + "6.", "octets_tx": IFX + "10."}
CAPTEURS = {"temp": "temp_c", "volt": "tension_v", "current": "courant_ma", "transmit": "tx_dbm", "receive": "rx_dbm"}
COL_SWITCH = ["heure", "switch", "port", "type", "vendeur", "modele", "serie", "debit_rx_gbps", "debit_tx_gbps",
              *CAPTEURS.values(), *COMPTEURS]
COL_TREX = ["heure", "tx_p0_gbps", "rx_p0_gbps", "tx_p1_gbps", "rx_p1_gbps", "envoyes_p0", "recus_p1",
            "envoyes_p1", "recus_p0", "erreurs_p0", "erreurs_p1", "cpu_pct"]
PAS_A_DESSINER = ["heure", "switch", "port", "type", "vendeur", "modele", "serie", "etat", "vitesse_mbps", "octets_rx", "octets_tx"]

trex = STLClient()
verrou = threading.Lock()
test = {"nom": "", "debut": 0, "fin": 0, "duree": 0, "trex": [], "switchs": {}, "avant": {}, "fichiers": {}, "csv_trex": None, "csv_switch": None}


def snmp(outil, ip, *oids):
    r = subprocess.run([outil, "-v3", "-l", "authPriv", "-u", "sonde", "-a", "SHA", "-A", MDP_AUTH, "-x", "AES",
                        "-X", MDP_PRIV, "-m", "", "-OnQUe", ip, *oids], capture_output=True, text=True, errors="replace")
    if r.returncode:
        raise RuntimeError(r.stderr.strip())
    return {o: v.strip(' "') for o, v in re.findall(r"^\.([\d.]+) = ?(.*)$", r.stdout, re.M)}


def table(ip, oid):
    return {o.split(".")[-1]: v for o, v in snmp("snmpbulkwalk", ip, oid).items()}


def decouvrir(ip, ports):
    interfaces, noms = table(ip, IFX + "1"), table(ip, ENT + "7")
    types, vendeurs, modeles, series = table(ip, ENT + "2"), table(ip, ENT + "12"), table(ip, ENT + "13"), table(ip, ENT + "11")
    echelles, precisions = table(ip, CAP + "2"), table(ip, CAP + "3")
    res = {}
    for port in ports:
        p = {"num": "", "capteurs": {}, "sfp": {}}
        for n, nom in interfaces.items():
            if nom == port:
                p["num"] = n
        if not p["num"]:
            raise RuntimeError(f"port {port} introuvable")
        motif = re.compile(r"(?<![\d/])" + re.search(r"[\d/]+$", port).group() + r"(?![\d/])")
        for n, nom in noms.items():
            if motif.search(nom) and n in echelles:
                for mot, colonne in CAPTEURS.items():
                    if mot in nom.lower():
                        p["capteurs"][colonne] = (n, 10.0 ** (3 * (int(echelles[n]) - 9) - int(precisions[n])) * (1000 if colonne == "courant_ma" else 1))
            elif motif.search(nom) and vendeurs.get(n):
                p["sfp"] = {"type": types.get(n), "vendeur": vendeurs[n], "modele": modeles.get(n), "serie": series.get(n)}
        res[port] = p
    return res


def en_cours():
    return time.time() < test["fin"] + 30


def suivre_switchs():
    infos = {}
    while True:
        if not en_cours():
            time.sleep(SECONDES)
            continue
        avant = test["avant"]
        for nom, (ip, ports) in SWITCHS.items():
            try:
                if nom not in infos:
                    infos[nom] = decouvrir(ip, ports)
                oids = []
                for p in infos[nom].values():
                    oids += [oid + p["num"] for oid in COMPTEURS.values()]
                    oids += [CAP + "4." + n for n, _ in p["capteurs"].values()]
                t = time.time()
                v = snmp("snmpget", ip, *oids)
                for port, p in infos[nom].items():
                    d = {"heure": time.strftime("%Y-%m-%d %H:%M:%S"), "switch": nom, "port": port, **p["sfp"]}
                    for colonne, oid in COMPTEURS.items():
                        d[colonne] = v.get(oid + p["num"])
                    for colonne, (n, facteur) in p["capteurs"].items():
                        d[colonne] = round(int(v[CAP + "4." + n]) * facteur, 4)
                    rx, tx = int(d["octets_rx"]), int(d["octets_tx"])
                    if (nom, port) in avant:
                        t0, rx0, tx0 = avant[nom, port]
                        d["debit_rx_gbps"] = round((rx - rx0) * 8 / (t - t0) / 1e9, 2)
                        d["debit_tx_gbps"] = round((tx - tx0) * 8 / (t - t0) / 1e9, 2)
                    avant[nom, port] = t, rx, tx
                    with verrou:
                        test["switchs"].setdefault(nom + " " + port, []).append(d)
                        ecrire(test["csv_switch"], d)
            except Exception as e:
                print(f"{nom} : erreur {e}")
                # import traceback; traceback.print_exc()
        time.sleep(SECONDES)


def suivre_trex():
    while True:
        if not en_cours():
            time.sleep(SECONDES)
            continue
        try:
            with verrou:
                s = trex.get_stats(ports=[0, 1])
                a, b = s[0], s[1]
                debits = [round(x / 1e9, 2) for x in (a["tx_bps"], a["rx_bps"], b["tx_bps"], b["rx_bps"])]
                d = dict(zip(COL_TREX, [time.strftime("%Y-%m-%d %H:%M:%S"), *debits, a["opackets"], b["ipackets"],
                                        b["opackets"], a["ipackets"], a["ierrors"], b["ierrors"],
                                        round(s["global"]["cpu_util"], 1)]))
                test["trex"].append(d)
                ecrire(test["csv_trex"], d)
        except Exception as e:
            print(f"TRex : erreur {e}")
        time.sleep(SECONDES)


def ouvrir_csv(nom, colonnes):
    f = open(nom, "w", newline="", encoding="utf-8")
    w = csv.DictWriter(f, colonnes, delimiter=";")
    w.writeheader()
    return f, w


def ecrire(sortie, d):
    if sortie:
        f, w = sortie
        w.writerow({k: str(x).replace(".", ",") if isinstance(x, float) else x for k, x in d.items()})
        f.flush()


def demarrer(nom, debit, taille, duree):
    with verrou:
        trex.reset(ports=[0, 1])
        for port, (src, dst) in enumerate([("16.0.0.1", "48.0.0.1"), ("48.0.0.1", "16.0.0.1")]):
            paquet = Ether() / IP(src=src, dst=dst) / UDP(sport=1025, dport=12, chksum=0)
            paquet = paquet / ("x" * max(0, taille - 4 - len(paquet)))
            trex.add_streams(STLStream(packet=STLPktBuilder(pkt=paquet), mode=STLTXCont(pps=1)), ports=[port])
        trex.clear_stats(ports=[0, 1])
        date = time.strftime("%Y-%m-%d_%Hh%Mm%S")
        nom_fichier = re.sub(r"[^\w.-]", "_", nom)
        fichiers = {"trex": f"trex_{date}_{nom_fichier}.csv", "switchs": f"switchs_{date}_{nom_fichier}.csv"}
        test.update(nom=nom, debut=time.time(), fin=time.time() + duree, duree=duree, trex=[], switchs={}, avant={},
                    fichiers=fichiers, csv_trex=ouvrir_csv(fichiers["trex"], COL_TREX),
                    csv_switch=ouvrir_csv(fichiers["switchs"], COL_SWITCH))
        trex.start(ports=[0, 1], mult=debit, duration=duree, force=True)


def arreter():
    with verrou:
        trex.stop(ports=[0, 1])
        test["fin"] = min(test["fin"], time.time())


def nombre(x):
    try:
        return float(str(x).replace(",", "."))
    except ValueError:
        return None


def donnees():
    with verrou:
        sources = {"TRex": list(test["trex"]), **{k: list(v) for k, v in test["switchs"].items()}}
        actif = bool(trex.is_traffic_active([0, 1]))
    courbes = {}
    for nom, lignes in sources.items():
        if not lignes:
            continue
        lignes = lignes[::len(lignes) // 3000 + 1] + lignes[-1:]
        courbes[nom] = {c: [nombre(l.get(c)) for l in lignes] for c in lignes[-1] if c not in PAS_A_DESSINER}
        courbes[nom]["t"] = [calendar.timegm(time.strptime(l["heure"], "%Y-%m-%d %H:%M:%S")) * 1000 for l in lignes]
    dernier = sources["TRex"][-1] if sources["TRex"] else {}
    return {"actif": actif, "nom": test["nom"], "ecoule": time.time() - test["debut"], "duree": test["duree"],
            "dernier": dernier, "courbes": courbes,
            "ports": [[*k.split(" "), v[-1].get("etat"), v[-1].get("type"), v[-1].get("serie"), v[-1].get("vitesse_mbps")] for k, v in sources.items() if k != "TRex" and v]}


class Serveur(BaseHTTPRequestHandler):
    def repondre(self, code, contenu, type_="application/json"):
        corps = contenu.encode() if isinstance(contenu, str) else json.dumps(contenu).encode()
        self.send_response(code)
        self.send_header("Content-Type", type_ + "; charset=utf-8")
        self.end_headers()
        self.wfile.write(corps)

    def do_GET(self):
        if self.path == "/donnees":
            self.repondre(200, donnees())
        elif self.path in ("/csv/trex", "/csv/switchs") and test["fichiers"]:
            nom = test["fichiers"][self.path[5:]]
            with open(nom, "rb") as f:
                corps = f.read()
            self.send_response(200)
            self.send_header("Content-Type", "text/csv; charset=utf-8")
            self.send_header("Content-Disposition", f'attachment; filename="{nom}"')
            self.end_headers()
            self.wfile.write(corps)
        else:
            self.repondre(200, PAGE, "text/html")

    def do_POST(self):
        try:
            if self.path == "/arreter":
                arreter()
            else:
                f = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                debit, taille = f["debit"].strip().lower().replace(" ", ""), int(f["taille"])
                m = re.fullmatch(r"(\d+)([smh])", f["duree"].strip().lower())
                if not re.fullmatch(r"\d+(\.\d+)?(%|gbps|mbps|kbps|mpps|kpps|pps)", debit):
                    raise ValueError("débit invalide : écris par exemple 99%, 5gbps ou 1mpps")
                if not 64 <= taille <= 9216:
                    raise ValueError("taille invalide : entre 64 et 9216 octets")
                if not m:
                    raise ValueError("durée invalide : écris par exemple 120s, 30m ou 24h")
                demarrer(f["nom"].strip() or "test", debit, taille, int(m[1]) * {"s": 1, "m": 60, "h": 3600}[m[2]])
            self.repondre(200, {"ok": True})
        except Exception as e:
            self.repondre(400, {"erreur": str(e)})

    def log_message(self, *args):
        pass


PAGE = r'''<!DOCTYPE html><html lang="fr"><head><meta charset="utf-8"><title>Banc SFP</title><style>
body{font:15px system-ui,sans-serif;color:#191919;background:#fff;max-width:1100px;margin:16px auto;padding:0 12px}
h1{margin:0 0 10px}form{display:flex;flex-wrap:wrap;gap:10px 16px;align-items:end;background:#f5f5f5;padding:12px;border-radius:8px}
form label{display:flex;flex-direction:column;font-size:13px;color:#555;gap:3px}form input{font:inherit;padding:5px 8px;border:1px solid #bbb;border-radius:6px;width:110px}
button{font:inherit;padding:6px 16px;border:0;border-radius:6px;color:#fff;cursor:pointer}#go{background:#1d6b3a}#stop{background:#b3261e}button:disabled{opacity:.4;cursor:default}
#haut{display:flex;flex-wrap:wrap;gap:12px 40px;margin:12px 0;align-items:start}#etat{flex:1;min-width:300px}#l1{font-weight:600}#l2,#liens{margin-top:4px;font-variant-numeric:tabular-nums}#ports{border-collapse:collapse;font-size:14px}#ports td{padding:2px 10px 2px 0}.up{color:#1d6b3a;font-weight:600}.down{color:#b3261e;font-weight:600}#erreur{color:#b3261e}p{margin:8px 0}p label{margin-right:14px;display:inline-block}i{display:inline-block;width:16px;height:4px;margin:0 4px 3px 0}
h2{font-size:14px;margin:14px 0 4px}h2 span{font-weight:400;margin-left:12px}canvas{width:100%;height:170px;cursor:crosshair}
</style></head><body><h1>Banc de test SFP</h1>
<form id="f"><label>Nom du test<input id="nom" value="FS.com"></label><label>Débit par port<input id="debit" value="99%"></label>
<label>Taille (octets)<input id="taille" value="1518"></label><label>Durée<input id="duree" value="24h"></label>
<button id="go">Démarrer</button><button id="stop" type="button">Arrêter</button></form>
<div id="haut"><div id="etat"><div id="l1"></div><div id="l2"></div><div id="liens" hidden><a href="/csv/trex">CSV TRex</a> | <a href="/csv/switchs">CSV switchs</a></div></div><table id="ports"></table></div><div id="erreur"></div>
<p>Glisser pour zoomer, double-cliquer pour revenir.</p><p id="courbes"></p><p id="criteres"></p><div id="graphes"></div>
<script>
const C = ['#666666', '#257de0', '#f47230', '#00b894', '#f2a600', '#ee7fac', '#008a17', '#6a4ce2', '#ec4647'];
const UNITES = {gbps: 'Gbit/s', envoyes: 'paquets', recus: 'paquets', erreurs: 'paquets', rejets: 'paquets', crc: 'trames',
  cpu_pct: '%', temp_c: '°C', tension_v: 'V', courant_ma: 'mA', dbm: 'dBm'};
const unite = c => Object.entries(UNITES).filter(([cle]) => c.includes(cle)).map(([, u]) => u)[0] || '';
const DEFAUT = ['rx_p0_gbps', 'rx_p1_gbps', 'crc', 'temp_c', 'rx_dbm'], caches = new Set(), masques = new Set(), graphes = {};
let D = {}, noms = [], t0 = 0, t1 = 1, zoome = false;
const q = id => document.getElementById(id);
const heure = t => new Date(t).toLocaleString('fr-FR', {day: '2-digit', month: '2-digit', hour: '2-digit', minute: '2-digit', second: '2-digit', timeZone: 'UTC'});
const courbes = c => noms.filter(n => D[n][c] && !caches.has(n));
const couleur = n => C[noms.indexOf(n) % C.length];

function dessiner(g) {
  if (g.div.hidden) return;
  const L = g.cv.width = g.cv.clientWidth, H = g.cv.height = 170, x = g.cv.getContext('2d');
  let a = Infinity, b = -Infinity;
  for (const n of courbes(g.c)) D[n][g.c].forEach((v, i) => {
    if (v !== null && D[n].t[i] >= t0 && D[n].t[i] <= t1) { a = Math.min(a, v); b = Math.max(b, v); }
  });
  if (a > b) return;
  if (a == b) b = a + 1;
  const px = t => 80 + (t - t0) / (t1 - t0) * (L - 90), py = v => 140 - (v - a) / (b - a) * 130;
  x.font = '12px system-ui';
  for (let k = 0; k < 4; k++) {
    const v = a + (b - a) * k / 3, t = t0 + (t1 - t0) * k / 3;
    x.fillStyle = '#eeeeee'; x.fillRect(80, py(v), L - 90, 1);
    x.fillStyle = '#666666'; x.textAlign = 'right'; x.fillText(v.toLocaleString('fr-FR', {maximumFractionDigits: 3}), 74, py(v) + 4);
    x.textAlign = k == 0 ? 'left' : k == 3 ? 'right' : 'center'; x.fillText(heure(t), px(t), 162);
  }
  x.save(); x.beginPath(); x.rect(80, 5, L - 90, 140); x.clip(); x.lineWidth = 2;
  for (const n of courbes(g.c)) {
    x.strokeStyle = couleur(n); x.beginPath();
    D[n][g.c].forEach((v, i) => { if (v !== null) x.lineTo(px(D[n].t[i]), py(v)); });
    x.stroke();
  }
  x.restore();
}

function creer_graphe(c) {
  const div = document.createElement('div');
  div.innerHTML = '<h2>' + c + ' (' + unite(c) + ')<span></span></h2><canvas></canvas>';
  q('graphes').append(div);
  const g = {c, div, cv: div.querySelector('canvas')}, info = div.querySelector('span');
  const instant = e => Math.max(t0, Math.min(t1, t0 + (e.offsetX - 80) / (g.cv.clientWidth - 90) * (t1 - t0)));
  let depart = null;
  g.cv.onmousedown = e => depart = instant(e);
  g.cv.onmouseup = e => {
    const fin = instant(e);
    if (depart !== null && Math.abs(fin - depart) > (t1 - t0) / 100) { zoome = true; t0 = Math.min(depart, fin); t1 = Math.max(depart, fin); tout(); }
    depart = null;
  };
  g.cv.ondblclick = () => { zoome = false; recadrer(); tout(); };
  g.cv.onmousemove = e => {
    const t = instant(e);
    info.textContent = heure(t) + courbes(c).map(n => {
      const i = D[n].t.findIndex(u => u >= t);
      return i < 0 || D[n][c][i] === null ? '' : ' | ' + n + ' : ' + D[n][c][i].toLocaleString('fr-FR', {maximumFractionDigits: 4}) + ' ' + unite(c);
    }).join('');
  };
  g.cv.onmouseleave = () => info.textContent = '';
  g.div.hidden = !DEFAUT.includes(c);
  case_a_cocher('criteres', c, !g.div.hidden, coche => { g.div.hidden = !coche; dessiner(g); });
  graphes[c] = g;
}

function case_a_cocher(zone, texte, cochee, action) {
  const l = document.createElement('label');
  l.innerHTML = '<input type="checkbox"' + (cochee ? ' checked' : '') + '> ' + texte;
  l.firstChild.onchange = e => action(e.target.checked);
  q(zone).append(l);
}

function recadrer() {
  const temps = noms.flatMap(n => [D[n].t[0], D[n].t[D[n].t.length - 1]]);
  if (temps.length) { t0 = Math.min(...temps); t1 = Math.max(...temps, t0 + 1000); }
}
function tout() { Object.values(graphes).forEach(dessiner); }

async function actualiser() {
  const r = await (await fetch('/donnees')).json();
  D = r.courbes;
  for (const n of Object.keys(D)) if (!noms.includes(n)) {
    noms.push(n);
    case_a_cocher('courbes', '<i style="background:' + couleur(n) + '"></i>' + n, true, oui => { oui ? caches.delete(n) : caches.add(n); tout(); });
  }
  for (const n of noms) for (const c of Object.keys(D[n] || {})) if (c != 't' && !graphes[c]) creer_graphe(c);
  if (!zoome) recadrer();
  tout();
  const ecoule = r.ecoule, h = s => Math.floor(s / 3600) + ' h ' + String(Math.floor(s % 3600 / 60)).padStart(2, '0');
  const g = v => v === undefined ? '-' : String(v).replace('.', ','), d = r.dernier;
  q('l1').textContent = r.actif ? 'Test « ' + r.nom + ' » en cours depuis ' + h(ecoule) + ' sur ' + h(r.duree)
    : r.nom ? 'Test « ' + r.nom + ' » terminé. Résultats dans les CSV du dossier TRex.' : 'Aucun test en cours.';
  q('liens').hidden = !r.nom;
  q('l2').textContent = 'Port 0 : Tx ' + g(d.tx_p0_gbps) + ' Rx ' + g(d.rx_p0_gbps) + ' Gb/s   |   Port 1 : Tx ' + g(d.tx_p1_gbps) + ' Rx ' + g(d.rx_p1_gbps) + ' Gb/s';
  q('ports').innerHTML = r.ports.map(([sw, port, etat, type, serie, vit]) => '<tr><td><b>' + sw + '</b></td><td>' + port + '</td><td class="' + (etat == '1' ? 'up">UP' : 'down">DOWN') + '</td><td>' + (type || 'SFP ?') + '</td><td>' + (serie || '') + '</td><td>' + (vit ? vit / 1000 + ' Gbit/s' : '') + '</td></tr>').join('');
  q('go').disabled = r.actif; q('stop').disabled = !r.actif;
}

async function envoyer(url, corps) {
  const r = await fetch(url, {method: 'POST', body: JSON.stringify(corps || {})});
  q('erreur').textContent = r.ok ? '' : (await r.json()).erreur;
  if (r.ok && url == '/demarrer') { zoome = false; noms = []; q('courbes').innerHTML = q('criteres').innerHTML = q('graphes').innerHTML = ''; Object.keys(graphes).forEach(k => delete graphes[k]); }
  actualiser();
}
q('f').onsubmit = e => { e.preventDefault(); envoyer('/demarrer', {nom: q('nom').value, debit: q('debit').value, taille: q('taille').value, duree: q('duree').value}); };
q('stop').onclick = () => { if (confirm('Arrêter le trafic ?')) envoyer('/arreter'); };
window.onresize = tout;
actualiser();
setInterval(actualiser, 5000);
</script></body></html>'''


while True:
    try:
        trex.connect()
        break
    except Exception as e:
        print(f"TRex pas encore prêt, nouvel essai dans 5 s : {e}")
        time.sleep(5)
threading.Thread(target=suivre_trex, daemon=True).start()
threading.Thread(target=suivre_switchs, daemon=True).start()
print(f"Page : http://<IP_de_la_VM>:{PORT_WEB}  (Ctrl+C pour arrêter la page, le trafic continue)")
try:
    ThreadingHTTPServer(("", PORT_WEB), Serveur).serve_forever()
except KeyboardInterrupt:
    pass
finally:
    trex.disconnect(stop_traffic=False)
