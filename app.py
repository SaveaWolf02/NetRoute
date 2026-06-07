"""
NetRoute - Enterprise Edition
Backend FastAPI per la gestione e visualizzazione della topologia di rete.

Funzionalità principali:
  - Serve il frontend HTML via GET /
  - Espone API REST per nodi (CRUD) e archi (CRUD)
  - Calcola percorsi ECMP con NetworkX (all_shortest_paths pesato sulla metrica)
  - Persiste la topologia su file JSON locale (topology.json)
  - Supporta backup/restore della topologia via endpoint dedicati
"""

import json
import os
from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse
from pydantic import BaseModel
from typing import Optional, List, Dict, Any
import networkx as nx
import uvicorn

# ============================================================
# INIZIALIZZAZIONE APP
# ============================================================

app = FastAPI(title="NetRoute - Enterprise Edition")

# Grafo diretto (DiGraph): i link di rete hanno direzione (es. routing asimmetrico)
G = nx.DiGraph()

# Percorso del file JSON di persistenza
TOPOLOGY_FILE = "topology.json"


# ============================================================
# MODELLI PYDANTIC — validazione automatica dei payload JSON
# ============================================================

class NodeItem(BaseModel):
    """Rappresenta un apparato di rete (router, switch, firewall, PC, VLAN)."""
    id:          str
    description: str
    type:        str           # Router | Switch | Firewall | PC | Database | VLAN
    ip:          str
    parent_id:   Optional[str]   = None  # Usato per VLAN: indica lo switch padre
    sede:        Optional[str]   = None  # Sede/edificio per il raggruppamento visivo
    x:           Optional[float] = None  # Posizione X sul canvas Cytoscape
    y:           Optional[float] = None  # Posizione Y sul canvas Cytoscape


class SinglePositionItem(BaseModel):
    """Posizione di un singolo nodo (aggiornata al drag-free)."""
    x: float
    y: float


class BulkPositionItem(BaseModel):
    """Elemento della lista per l'aggiornamento massivo delle posizioni (auto-layout)."""
    id: str
    x:  float
    y:  float


class EdgeItem(BaseModel):
    """Rappresenta un arco direzionato (link/rotta) tra due nodi."""
    source:             str
    target:             str
    subnet_destination: str    # Rete/sottorete raggiungibile tramite questo link
    protocol:           str    # Connected | OSPF | BGP | Static | VLAN-Map
    metric:             int    # Costo della rotta (usato da Dijkstra/ECMP)
    bandwidth:          int    # Larghezza di banda in Gbps (influenza spessore arco nel grafo)


# ============================================================
# PERSISTENZA — salvataggio e caricamento del file JSON
# ============================================================

def save_topology():
    """
    Serializza il grafo NetworkX in formato JSON e lo scrive su disco.
    Il formato è compatibile con load_topology() per il ripristino.
    """
    data = {
        "nodes": [
            (node_id, {
                "description": d["description"],
                "type":        d["type"],
                "ip":          d["ip"],
                "parent_id":   d.get("parent_id"),
                "sede":        d.get("sede"),
                "x":           d.get("x"),
                "y":           d.get("y")
            })
            for node_id, d in G.nodes(data=True)
        ],
        "edges": [
            (source, target, {
                "subnet_destination": d["subnet_destination"],
                "protocol":          d["protocol"],
                "metric":            d["metric"],
                "bandwidth":         d.get("bandwidth", 1)
            })
            for source, target, d in G.edges(data=True)
        ]
    }
    with open(TOPOLOGY_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=4, ensure_ascii=False)


def load_topology():
    """
    Carica la topologia dal file JSON e ricostruisce il grafo NetworkX in memoria.
    Se il file non esiste o è corrotto, inizializza un grafo vuoto e lo salva.
    """
    global G
    G = nx.DiGraph()

    if os.path.exists(TOPOLOGY_FILE):
        try:
            with open(TOPOLOGY_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            G.add_nodes_from(data.get("nodes", []))
            for source, target, edge_data in data.get("edges", []):
                G.add_edge(source, target, **edge_data)
            return
        except Exception as e:
            print(f"[ERRORE] Caricamento topologia fallito: {e}")

    save_topology()


# Carica la topologia all'avvio del server
load_topology()


# ============================================================
# ENDPOINT: GET /api/graph
# Restituisce tutti i nodi e gli archi nel formato atteso da Cytoscape.js
# ============================================================

@app.get("/api/graph")
def get_graph():
    """
    Restituisce la topologia completa in formato Cytoscape:
    {
        "nodes": [ { "data": {...}, "position": {...} }, ... ],
        "edges": [ { "data": {...} }, ... ]
    }
    Le posizioni vengono incluse solo se precedentemente salvate tramite drag.
    """
    elements = {"nodes": [], "edges": []}

    for node_id, data in G.nodes(data=True):
        node_ele = {
            "data": {
                "id":          node_id,
                "description": data["description"],
                "type":        data["type"],
                "ip":          data["ip"],
                "parent_id":   data.get("parent_id"),
                "sede":        data.get("sede")
            }
        }
        x, y = data.get("x"), data.get("y")
        if x is not None and y is not None:
            node_ele["position"] = {"x": x, "y": y}
        elements["nodes"].append(node_ele)

    for source, target, data in G.edges(data=True):
        elements["edges"].append({
            "data": {
                "id":                 f"{source}-{target}",
                "source":             source,
                "target":             target,
                "subnet_destination": data["subnet_destination"],
                "protocol":           data["protocol"],
                "metric":             data["metric"],
                "bandwidth":          data.get("bandwidth", 1)
            }
        })

    return elements


# ============================================================
# ENDPOINT: GET /api/path — calcolo ECMP multi-path
# ============================================================

@app.get("/api/path")
def get_path(
    source: str,
    target: str,
    disabled_nodes: Optional[str] = None,
    disabled_edges: Optional[str] = None
):
    """
    Calcola tutti i percorsi di costo minimo (ECMP) tra source e target
    usando il peso 'metric' sugli archi.

    Parametri query:
      source          (str): ID del nodo sorgente
      target          (str): ID del nodo di destinazione
      disabled_nodes  (str): ID nodi da escludere, separati da virgola
      disabled_edges  (str): coppie "source|target" da escludere, separate da virgola

    Returns:
      { "paths": [ [nodo1, nodo2, ...], ... ] }
    """
    try:
        # Crea una copia del grafo per non modificare quello in memoria
        H = G.copy()

        # Rimuove i nodi disabilitati (simulazione guasto)
        if disabled_nodes:
            for node_id in disabled_nodes.split(','):
                node_id = node_id.strip()
                if node_id and H.has_node(node_id):
                    H.remove_node(node_id)

        # Rimuove gli archi disabilitati (formato: "source|target")
        if disabled_edges:
            for pair in disabled_edges.split(','):
                pair = pair.strip()
                if '|' in pair:
                    src, tgt = pair.split('|', 1)
                    if H.has_edge(src, tgt):
                        H.remove_edge(src, tgt)

        paths = list(nx.all_shortest_paths(H, source=source, target=target, weight='metric'))
        return {"paths": paths}
    except nx.NetworkXNoPath:
        raise HTTPException(status_code=404, detail="Nessuna rotta valida (considera i guasti attivi).")
    except nx.NodeNotFound:
        raise HTTPException(status_code=400, detail="Uno o entrambi i dispositivi non trovati.")


# ============================================================
# ENDPOINT: Backup & Restore della topologia
# ============================================================

@app.get("/api/backup")
def backup_network():
    """
    Restituisce il contenuto grezzo del file topology.json.
    Il frontend può scaricarlo come file .json per backup locale.
    """
    if os.path.exists(TOPOLOGY_FILE):
        with open(TOPOLOGY_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    return {}


@app.post("/api/restore")
def restore_network(payload: Dict[str, Any]):
    """
    Sovrascrive il file topology.json con il payload fornito e ricarica
    il grafo in memoria. Usato per ripristinare un backup precedente.

    Il payload deve rispettare il formato generato da save_topology().
    """
    try:
        with open(TOPOLOGY_FILE, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=4)
        load_topology()  # Ricostruisce il grafo NetworkX dal file appena scritto
        return {"message": "Rete ripristinata con successo!"}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ============================================================
# ENDPOINT: Serve il frontend HTML
# ============================================================

@app.get("/", response_class=HTMLResponse)
def serve_frontend():
    """
    Restituisce il file index.html come risposta HTML.
    Cytoscape.js e tutta la logica UI sono contenuti in quel file.
    """
    with open("index.html", "r", encoding="utf-8") as f:
        return f.read()


# ============================================================
# ENDPOINT: Aggiornamento posizioni nodi (drag e auto-layout)
# ============================================================

@app.post("/api/nodes/{node_id}/position")
def update_node_position(node_id: str, pos: SinglePositionItem):
    """
    Aggiorna la posizione di un singolo nodo dopo il drag-free nel canvas.
    Ignora silenziosamente gli ID non presenti nel grafo (es. nodi compound
    sede generati lato-client che non vengono mai persistiti).
    """
    if G.has_node(node_id):
        G.nodes[node_id]['x'] = pos.x
        G.nodes[node_id]['y'] = pos.y
        save_topology()
    return {"message": "OK"}


@app.post("/api/nodes/positions/bulk")
def bulk_update_positions(positions: List[BulkPositionItem]):
    """
    Aggiorna le posizioni di tutti i nodi in una singola richiesta.
    Usato dopo l'auto-layout (triggerAutoLayout nel frontend) per evitare
    N chiamate HTTP separate.
    """
    for pos in positions:
        if G.has_node(pos.id):
            G.nodes[pos.id]['x'] = pos.x
            G.nodes[pos.id]['y'] = pos.y
    save_topology()
    return {"message": "OK"}


# ============================================================
# ENDPOINT: CRUD Nodi
# ============================================================

@app.post("/api/nodes")
def add_node(node: NodeItem):
    """Aggiunge un nuovo nodo al grafo. Restituisce 400 se l'ID è già in uso."""
    if G.has_node(node.id):
        raise HTTPException(status_code=400, detail="ID già registrato. Scegli un ID diverso.")

    G.add_node(
        node.id,
        description=node.description,
        type=node.type,
        ip=node.ip,
        parent_id=node.parent_id,
        sede=node.sede,
        x=node.x,
        y=node.y
    )
    save_topology()
    return {"message": "Nodo salvato con successo."}


@app.put("/api/nodes/{node_id}")
def update_node(node_id: str, node: NodeItem):
    """
    Aggiorna i campi di un nodo esistente.
    L'ID non è modificabile perché è la chiave del nodo nel grafo.
    """
    if not G.has_node(node_id):
        raise HTTPException(status_code=404, detail="Nodo non trovato.")

    G.nodes[node_id].update({
        "description": node.description,
        "type":        node.type,
        "ip":          node.ip,
        "sede":        node.sede,
        "parent_id":   node.parent_id if node.type == "VLAN" else None
    })
    save_topology()
    return {"message": "Nodo modificato con successo."}


@app.delete("/api/nodes/{node_id}")
def delete_node(node_id: str):
    """
    Rimuove un nodo dal grafo. NetworkX rimuove automaticamente
    tutti gli archi incidenti (entranti e uscenti) sul nodo eliminato.
    """
    if G.has_node(node_id):
        G.remove_node(node_id)
        save_topology()
    return {"message": "Nodo e link associati rimossi con successo."}


# ============================================================
# ENDPOINT: CRUD Archi / Link
# ============================================================

@app.post("/api/edges")
def add_edge(edge: EdgeItem):
    """
    Aggiunge un arco direzionato tra source e target.
    Restituisce 400 se uno dei due nodi non esiste nel grafo.
    """
    if not G.has_node(edge.source) or not G.has_node(edge.target):
        raise HTTPException(status_code=400, detail="Uno o entrambi i nodi non trovati.")

    G.add_edge(
        edge.source,
        edge.target,
        subnet_destination=edge.subnet_destination,
        protocol=edge.protocol,
        metric=edge.metric,
        bandwidth=edge.bandwidth
    )
    save_topology()
    return {"message": "Rotta salvata con successo."}


@app.delete("/api/edges")
def delete_edge(source: str, target: str):
    """
    Rimuove un arco direzionato tra source e target.
    Parametri passati come query string: /api/edges?source=RT-A&target=RT-B
    """
    if G.has_edge(source, target):
        G.remove_edge(source, target)
        save_topology()
    return {"message": "Rotta rimossa con successo."}


# ============================================================
# AVVIO DIRETTO
# ============================================================

if __name__ == "__main__":
    # Avvia il server Uvicorn in modalità locale (solo loopback)
    uvicorn.run(app, host="127.0.0.1", port=8000)