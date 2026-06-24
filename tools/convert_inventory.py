#!/usr/bin/env python3
"""
bb_inventory_convert.py — Convertit un inventaire BlueBanquise (Ansible)
vers un format à plat orienté fichiers.

Entrée (BlueBanquise / Ansible) :
  inventory/
    cluster/
      nodes/          ← fichiers YAML   all: hosts: <hostname>: ...
      nodes.yml       ← idem, fichier unique accepté aussi
      groups/         ← fichiers INI sans extension
    *.ini             ← inventaires INI additionnels
    group_vars/
      all.yml | all/  ← vars globales
      <group>.yml | <group>/  ← vars de groupe

Sortie :
  inventory/
    nodes.yaml                      ← groupes + hosts (sans wrapper "all")
    hostvars/<host>/<host>.yaml     ← variables claires
    hostvars/<host>/<host>.vault    ← variables vault_ (préfixe obligatoire)
    groupvars/<group>/<group>.yaml
    groupvars/<group>/<group>.vault

Usage :
  python3 bb_inventory_convert.py -I /chemin/vers/workdir -O /chemin/sortie
  python3 bb_inventory_convert.py                          # workdir = .
"""

import argparse
import os
import re
import sys
from pathlib import Path
from typing import Any

import yaml

# ---------------------------------------------------------------------------
# Helpers YAML
# ---------------------------------------------------------------------------

def _yaml_load(path: Path) -> Any:
    with path.open(encoding="utf-8") as fh:
        return yaml.safe_load(fh)


def _yaml_dump(data: Any) -> str:
    return yaml.dump(
        data,
        default_flow_style=False,
        allow_unicode=True,
        sort_keys=False,
    )


def _write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def _split_vault(variables: dict) -> tuple[dict, dict]:
    """Sépare les variables normales des variables vault_ (préfixe)."""
    plain: dict = {}
    vault: dict = {}
    for k, v in variables.items():
        if k.startswith("vault_") or _is_vault_string(v):
            vault[k] = v
        else:
            plain[k] = v
    return plain, vault


def _is_vault_string(value: Any) -> bool:
    """Détecte une valeur chiffrée Ansible Vault ($ANSIBLE_VAULT;...)."""
    if isinstance(value, str):
        return value.strip().startswith("$ANSIBLE_VAULT;")
    return False


# ---------------------------------------------------------------------------
# Lecture de l'inventaire source
# ---------------------------------------------------------------------------

class BlueBanquiseReader:
    """
    Lit un inventaire BlueBanquise et expose :
      .hosts        dict[hostname, dict]   variables de host (peut être vide)
      .groups       dict[groupname, dict]  {'hosts': [...], 'children': [...], 'vars': {...}}
      .group_vars   dict[groupname, dict]  variables de groupe
    """

    def __init__(self, inventory_dir: Path) -> None:
        self.inv = inventory_dir
        self.hosts: dict[str, dict] = {}          # host → vars inline
        self.groups: dict[str, dict] = {}         # group → {hosts, children, vars}
        self.group_vars: dict[str, dict] = {}     # group → merged vars

    # ------------------------------------------------------------------
    # Point d'entrée
    # ------------------------------------------------------------------

    def read(self) -> None:
        self._read_node_yaml_files()
        self._read_ini_files()
        self._read_group_vars()

    # ------------------------------------------------------------------
    # Fichiers YAML de nœuds  (cluster/nodes/**/*.yml)
    # ------------------------------------------------------------------

    def _read_node_yaml_files(self) -> None:
        """Charge tous les .yml sous cluster/nodes/ (et cluster/*.yml)."""
        search_roots = [
            self.inv / "cluster" / "nodes",
            self.inv / "cluster",   # nodes.yml à la racine de cluster/
        ]
        visited: set[Path] = set()
        for root in search_roots:
            if not root.exists():
                continue
            pattern = "**/*.yml" if root == self.inv / "cluster" / "nodes" else "*.yml"
            for yml_path in sorted(root.glob(pattern)):
                if yml_path in visited:
                    continue
                visited.add(yml_path)
                self._parse_nodes_yaml(yml_path)

    def _parse_nodes_yaml(self, path: Path) -> None:
        data = _yaml_load(path)
        if not isinstance(data, dict):
            return
        # Format BlueBanquise : all: hosts: <hostname>: {...}
        hosts_dict = (
            (data.get("all") or {}).get("hosts")
            or data.get("hosts")
            or {}
        )
        if not isinstance(hosts_dict, dict):
            return
        for hostname, hvars in hosts_dict.items():
            self.hosts.setdefault(hostname, {})
            if isinstance(hvars, dict):
                self.hosts[hostname].update(hvars)

    # ------------------------------------------------------------------
    # Fichiers INI (groups/ et *.ini à la racine)
    # ------------------------------------------------------------------

    def _read_ini_files(self) -> None:
        ini_sources: list[Path] = []

        groups_dir = self.inv / "cluster" / "groups"
        if groups_dir.exists():
            ini_sources += sorted(groups_dir.iterdir())

        ini_sources += sorted(self.inv.glob("*.ini"))

        for p in ini_sources:
            if p.is_file():
                self._parse_ini(p)

    def _parse_ini(self, path: Path) -> None:
        """
        Parse un fichier INI Ansible manuellement (sans ConfigParser) pour éviter
        que le caractère ':' dans les plages node[1:4] ne soit interprété comme
        délimiteur clé/valeur.

        Sections reconnues :
          [group]           → membres
          [group:vars]      → variables de groupe inline
          [group:children]  → sous-groupes
        """
        raw = path.read_text(encoding="utf-8")

        # Gérer les plages Ansible : node[1:4] → node1 … node4
        def expand_range(token: str) -> list[str]:
            m = re.match(r"^(.+)\[(\d+):(\d+)\](.*)$", token)
            if not m:
                return [token.strip()]
            prefix, start, end, suffix = m.group(1), int(m.group(2)), int(m.group(3)), m.group(4)
            width = len(m.group(2))
            return [f"{prefix}{str(i).zfill(width)}{suffix}" for i in range(start, end + 1)]

        current_section: str | None = None
        current_type: str = "hosts"   # 'hosts' | 'vars' | 'children'

        for line in raw.splitlines():
            line = line.strip()
            # Ignorer commentaires et lignes vides
            if not line or line.startswith("#") or line.startswith(";"):
                continue

            # Nouvelle section ?
            if line.startswith("[") and line.endswith("]"):
                header = line[1:-1].strip()
                if header.endswith(":vars"):
                    current_section = header[:-5]
                    current_type = "vars"
                elif header.endswith(":children"):
                    current_section = header[:-9]
                    current_type = "children"
                else:
                    current_section = header
                    current_type = "hosts"
                # S'assurer que le groupe existe
                self.groups.setdefault(current_section, {"hosts": [], "children": [], "vars": {}})
                continue

            if current_section is None:
                continue

            g = self.groups[current_section]

            if current_type == "vars":
                # Ligne de variable : key = value  ou  key=value
                if "=" in line:
                    k, _, v = line.partition("=")
                    g["vars"][k.strip()] = v.strip()
                else:
                    g["vars"][line] = True

            elif current_type == "children":
                child = line.strip()
                if child and child not in g["children"]:
                    g["children"].append(child)

            else:  # "hosts"
                # Un token peut contenir des vars inline : hostname key=val key2=val2
                # On ne garde que le premier champ (le hostname/range)
                parts = line.split()
                if not parts:
                    continue
                host_token = parts[0]
                for hostname in expand_range(host_token):
                    hostname = hostname.strip()
                    if hostname and hostname not in g["hosts"]:
                        g["hosts"].append(hostname)
                        self.hosts.setdefault(hostname, {})

    # ------------------------------------------------------------------
    # group_vars/
    # ------------------------------------------------------------------

    def _read_group_vars(self) -> None:
        gv_dir = self.inv / "group_vars"
        if not gv_dir.exists():
            return
        for entry in sorted(gv_dir.iterdir()):
            group_name = entry.name
            merged: dict = {}
            if entry.is_file() and entry.suffix in (".yml", ".yaml"):
                group_name = entry.stem
                data = _yaml_load(entry)
                if isinstance(data, dict):
                    merged.update(data)
            elif entry.is_dir():
                for yml in sorted(entry.glob("**/*.yml")) + sorted(entry.glob("**/*.yaml")):
                    data = _yaml_load(yml)
                    if isinstance(data, dict):
                        merged.update(data)
            if merged:
                self.group_vars.setdefault(group_name, {})
                self.group_vars[group_name].update(merged)


# ---------------------------------------------------------------------------
# Écriture de l'inventaire cible
# ---------------------------------------------------------------------------

class TargetWriter:
    """
    Produit la structure :
      <output>/
        nodes.yaml
        hostvars/<host>/<host>.yaml
        hostvars/<host>/<host>.vault
        groupvars/<group>/<group>.yaml
        groupvars/<group>/<group>.vault
    """

    def __init__(self, output_dir: Path, reader: BlueBanquiseReader) -> None:
        self.out = output_dir
        self.r = reader

    def write(self) -> None:
        self._write_nodes_yaml()
        self._write_hostvars()
        self._write_groupvars()

    # ------------------------------------------------------------------
    # nodes.yaml
    # ------------------------------------------------------------------

    def _write_nodes_yaml(self) -> None:
        """
        Construit nodes.yaml sans wrapper top-level 'all'.

        Format cible :
          groups:
            <group>:
              hosts: [...]
              children: [...]
          hosts:
            <hostname>:   # (vide si pas de vars inline significatives)
        """
        groups_out: dict = {}
        for grp, info in sorted(self.r.groups.items()):
            entry: dict = {}
            if info["hosts"]:
                entry["hosts"] = sorted(info["hosts"])
            if info["children"]:
                entry["children"] = sorted(info["children"])
            # Les vars inline de groupe (depuis INI :vars) vont dans groupvars/
            # On les stocke ici aussi pour référence si petites
            groups_out[grp] = entry or None

        hosts_out: dict = {}
        for h in sorted(self.r.hosts.keys()):
            hosts_out[h] = None   # les vars sont dans hostvars/

        doc: dict = {}
        if groups_out:
            doc["groups"] = groups_out
        if hosts_out:
            doc["hosts"] = hosts_out

        _write_text(self.out / "nodes.yaml", _yaml_dump(doc))
        print(f"  ✔ nodes.yaml  ({len(hosts_out)} hôtes, {len(groups_out)} groupes)")

    # ------------------------------------------------------------------
    # hostvars/
    # ------------------------------------------------------------------

    def _write_hostvars(self) -> None:
        written = 0
        for hostname, hvars in sorted(self.r.hosts.items()):
            if not isinstance(hvars, dict):
                hvars = {}
            plain, vault = _split_vault(hvars)
            base = self.out / "hostvars" / hostname
            if plain:
                _write_text(base / f"{hostname}.yaml", _yaml_dump(plain))
                written += 1
            if vault:
                _write_text(base / f"{hostname}.vault", _yaml_dump(vault))
                written += 1
            # Créer le répertoire même si vide, pour signaler le host
            if not plain and not vault:
                (base).mkdir(parents=True, exist_ok=True)
        print(f"  ✔ hostvars/   ({len(self.r.hosts)} hôtes, {written} fichiers)")

    # ------------------------------------------------------------------
    # groupvars/
    # ------------------------------------------------------------------

    def _write_groupvars(self) -> None:
        # Fusionner les vars INI inline + group_vars/
        all_gvars: dict[str, dict] = {}

        for grp, info in self.r.groups.items():
            if info.get("vars"):
                all_gvars.setdefault(grp, {}).update(info["vars"])

        for grp, gvars in self.r.group_vars.items():
            all_gvars.setdefault(grp, {}).update(gvars)

        written = 0
        for grp, gvars in sorted(all_gvars.items()):
            plain, vault = _split_vault(gvars)
            base = self.out / "groupvars" / grp
            if plain:
                _write_text(base / f"{grp}.yaml", _yaml_dump(plain))
                written += 1
            if vault:
                _write_text(base / f"{grp}.vault", _yaml_dump(vault))
                written += 1
        print(f"  ✔ groupvars/  ({len(all_gvars)} groupes avec vars, {written} fichiers)")


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Convertit un inventaire BlueBanquise vers le format cible à plat."
    )
    p.add_argument(
        "-I", "--inventory",
        default=".",
        metavar="WORKDIR",
        help="Répertoire racine contenant inventory/  (défaut : répertoire courant)",
    )
    p.add_argument(
        "-O", "--output",
        default=None,
        metavar="OUTPUT_DIR",
        help="Répertoire de sortie (défaut : <WORKDIR>/inventory_converted)",
    )
    p.add_argument(
        "--dry-run",
        action="store_true",
        help="Affiche un résumé sans écrire de fichiers",
    )
    return p.parse_args()


def main() -> None:
    args = parse_args()

    workdir = Path(args.inventory).resolve()
    inv_dir = workdir / "inventory"
    if not inv_dir.exists():
        # Accepte aussi qu'on pointe directement sur le dossier inventory/
        if (workdir / "cluster").exists() or (workdir / "group_vars").exists():
            inv_dir = workdir
        else:
            sys.exit(f"[ERREUR] Impossible de trouver inventory/ dans : {workdir}")

    output_dir = Path(args.output).resolve() if args.output else workdir / "inventory_converted"

    print(f"\n BlueBanquise → Conversion d'inventaire")
    print(f"  Source  : {inv_dir}")
    print(f"  Sortie  : {output_dir}\n")

    reader = BlueBanquiseReader(inv_dir)
    reader.read()

    print(f"  Lecture terminée :")
    print(f"    {len(reader.hosts)} hôtes")
    print(f"    {len(reader.groups)} groupes")
    print(f"    {len(reader.group_vars)} groupes avec group_vars\n")

    if args.dry_run:
        print("  [dry-run] Aucun fichier écrit.")
        _dry_run_report(reader, output_dir)
        return

    writer = TargetWriter(output_dir, reader)
    writer.write()

    print(f"\n  Conversion terminée → {output_dir}")


def _dry_run_report(reader: BlueBanquiseReader, output_dir: Path) -> None:
    print("\n  Fichiers qui seraient générés :")
    print(f"    {output_dir}/nodes.yaml")
    for h, hvars in sorted(reader.hosts.items()):
        base = f"    {output_dir}/hostvars/{h}/{h}"
        hvars = hvars or {}
        plain, vault = _split_vault(hvars)
        if plain:
            print(f"{base}.yaml")
        if vault:
            print(f"{base}.vault")
        if not plain and not vault:
            print(f"    {output_dir}/hostvars/{h}/  (répertoire vide)")

    all_gvars: dict[str, dict] = {}
    for grp, info in reader.groups.items():
        if info.get("vars"):
            all_gvars.setdefault(grp, {}).update(info["vars"])
    for grp, gvars in reader.group_vars.items():
        all_gvars.setdefault(grp, {}).update(gvars)

    for grp, gvars in sorted(all_gvars.items()):
        base = f"    {output_dir}/groupvars/{grp}/{grp}"
        plain, vault = _split_vault(gvars)
        if plain:
            print(f"{base}.yaml")
        if vault:
            print(f"{base}.vault")


if __name__ == "__main__":
    main()
