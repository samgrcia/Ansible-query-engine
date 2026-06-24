#!/usr/bin/env python3
"""
convert_inventory.py

Convertit un inventaire Ansible existant (INI ou YAML, avec host_vars/ et group_vars/)
vers la structure attendue par ansible_query :

  inventory/
    nodes.yaml
    hostvars/<hostname>.yaml
    groupvars/<groupname>.yaml

Usage :
    python convert_inventory.py <chemin_vers_inventory_source>
"""

import sys
import os
import re
import logging
from dataclasses import dataclass, field
from pathlib import Path

try:
    from ruamel.yaml import YAML
except ImportError:
    print("Erreur : ruamel.yaml est requis. Installez-le avec : pip install ruamel.yaml")
    sys.exit(1)

# ---------------------------------------------------------------------------
# Configuration du logging
# ---------------------------------------------------------------------------

logging.basicConfig(
    level=logging.INFO,
    format="%(levelname)s: %(message)s"
)
log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Représentation interne commune
# ---------------------------------------------------------------------------

@dataclass
class HostData:
    name: str
    groups: list = field(default_factory=list)
    inline_vars: dict = field(default_factory=dict)


@dataclass
class GroupData:
    name: str
    parents: list = field(default_factory=list)
    children: list = field(default_factory=list)
    hosts: list = field(default_factory=list)
    inline_vars: dict = field(default_factory=dict)


@dataclass
class InventoryData:
    hosts: dict = field(default_factory=dict)       # name -> HostData
    groups: dict = field(default_factory=dict)      # name -> GroupData
    hostvars_files: dict = field(default_factory=dict)   # hostname -> dict
    groupvars_files: dict = field(default_factory=dict)  # groupname -> dict


# ---------------------------------------------------------------------------
# Utilitaires
# ---------------------------------------------------------------------------

yaml = YAML()
yaml.preserve_quotes = True
yaml.default_flow_style = False
yaml.indent(mapping=2, sequence=4, offset=2)


def load_yaml_file(path: Path) -> dict:
    """Charge un fichier YAML et retourne un dict (vide si fichier vide)."""
    with open(path, "r", encoding="utf-8") as f:
        data = yaml.load(f)
    return data or {}


def merge_dicts(base: dict, override: dict, context: str = "") -> dict:
    """
    Merge deux dicts. Les clés communes déclenchent un warning car
    une variable ne devrait être définie que dans un seul format.
    """
    result = dict(base)
    for key, value in override.items():
        if key in result:
            log.warning(
                "Variable '%s' définie dans plusieurs sources%s — "
                "la valeur du fichier host_vars/group_vars est conservée.",
                key,
                f" pour {context}" if context else ""
            )
        result[key] = value
    return result


def parse_ini_value(raw: str):
    """
    Convertit une valeur INI Ansible en type Python natif.
    Ex: "true" -> True, "42" -> 42, "\"texte\"" -> "texte"
    """
    if raw.lower() == "true":
        return True
    if raw.lower() == "false":
        return False
    if raw.startswith('"') and raw.endswith('"'):
        return raw[1:-1]
    if raw.startswith("'") and raw.endswith("'"):
        return raw[1:-1]
    try:
        return int(raw)
    except ValueError:
        pass
    try:
        return float(raw)
    except ValueError:
        pass
    return raw


def parse_ini_host_line(line: str):
    """
    Parse une ligne de host INI du type :
      node1 ansible_user=root env=prod
    Retourne (hostname, vars_dict).
    """
    parts = line.split()
    hostname = parts[0]
    vars_dict = {}
    for part in parts[1:]:
        if "=" in part:
            key, _, value = part.partition("=")
            vars_dict[key.strip()] = parse_ini_value(value.strip())
        else:
            log.warning("Token non reconnu sur la ligne du host '%s' : '%s'", hostname, part)
    return hostname, vars_dict


# ---------------------------------------------------------------------------
# Parser INI
# ---------------------------------------------------------------------------

def parse_ini_inventory(path: Path) -> InventoryData:
    """Parse un fichier d'inventaire au format INI Ansible."""
    data = InventoryData()
    current_section = None
    section_type = None  # "hosts", "children", "vars"
    current_group = None

    # S'assure que le groupe 'all' existe toujours
    data.groups["all"] = GroupData(name="all")
    data.groups["ungrouped"] = GroupData(name="ungrouped", parents=["all"])
    data.groups["all"].children.append("ungrouped")

    with open(path, "r", encoding="utf-8") as f:
        lines = f.readlines()

    for lineno, raw_line in enumerate(lines, 1):
        line = raw_line.strip()

        # Ignore commentaires et lignes vides
        if not line or line.startswith("#") or line.startswith(";"):
            continue

        # Détection d'une section [group], [group:children], [group:vars]
        section_match = re.match(r"^\[([^\]]+)\]$", line)
        if section_match:
            section_content = section_match.group(1).strip()
            if ":" in section_content:
                group_name, _, qualifier = section_content.partition(":")
                current_group = group_name.strip()
                section_type = qualifier.strip()  # "children" ou "vars"
            else:
                current_group = section_content
                section_type = "hosts"

            if current_group not in data.groups:
                data.groups[current_group] = GroupData(name=current_group)
            if current_group != "all" and current_group != "ungrouped":
                if "all" not in data.groups[current_group].parents:
                    data.groups[current_group].parents.append("all")
                if current_group not in data.groups["all"].children:
                    data.groups["all"].children.append(current_group)

            current_section = current_group
            continue

        # Contenu selon le type de section
        if section_type == "hosts" and current_group:
            hostname, inline_vars = parse_ini_host_line(line)
            if hostname not in data.hosts:
                data.hosts[hostname] = HostData(name=hostname)
            if current_group not in data.hosts[hostname].groups:
                data.hosts[hostname].groups.append(current_group)
            if hostname not in data.groups[current_group].hosts:
                data.groups[current_group].hosts.append(hostname)
            if inline_vars:
                data.hosts[hostname].inline_vars = merge_dicts(
                    data.hosts[hostname].inline_vars, inline_vars, hostname
                )

        elif section_type == "children" and current_group:
            child_group = line.strip()
            if child_group not in data.groups:
                data.groups[child_group] = GroupData(name=child_group)
            if current_group not in data.groups[child_group].parents:
                data.groups[child_group].parents.append(current_group)
            if child_group not in data.groups[current_group].children:
                data.groups[current_group].children.append(child_group)

        elif section_type == "vars" and current_group:
            if "=" in line:
                key, _, value = line.partition("=")
                data.groups[current_group].inline_vars[key.strip()] = parse_ini_value(value.strip())
            else:
                log.warning("Ligne de variable non reconnue (l.%d) dans [%s:vars] : '%s'",
                            lineno, current_group, line)

    # Hosts sans groupe explicite → ungrouped
    for host in data.hosts.values():
        if not host.groups:
            host.groups.append("ungrouped")
            data.groups["ungrouped"].hosts.append(host.name)

    return data


# ---------------------------------------------------------------------------
# Parser YAML inventory
# ---------------------------------------------------------------------------

def _parse_yaml_group(group_name: str, group_data: dict, data: InventoryData, parent: str = None):
    """Parcours récursif d'un groupe YAML Ansible."""
    if group_name not in data.groups:
        data.groups[group_name] = GroupData(name=group_name)

    group = data.groups[group_name]

    if parent and parent not in group.parents:
        group.parents.append(parent)
    if parent and group_name not in data.groups[parent].children:
        data.groups[parent].children.append(group_name)

    if not group_data:
        return

    # Vars inline du groupe
    if "vars" in group_data and isinstance(group_data["vars"], dict):
        group.inline_vars = merge_dicts(group.inline_vars, group_data["vars"], group_name)

    # Hosts du groupe
    if "hosts" in group_data and group_data["hosts"]:
        for hostname, host_vars in (group_data["hosts"] or {}).items():
            hostname = str(hostname)
            if hostname not in data.hosts:
                data.hosts[hostname] = HostData(name=hostname)
            if group_name not in data.hosts[hostname].groups:
                data.hosts[hostname].groups.append(group_name)
            if hostname not in group.hosts:
                group.hosts.append(hostname)
            if host_vars and isinstance(host_vars, dict):
                data.hosts[hostname].inline_vars = merge_dicts(
                    data.hosts[hostname].inline_vars, host_vars, hostname
                )

    # Sous-groupes (children)
    if "children" in group_data and group_data["children"]:
        for child_name, child_data in (group_data["children"] or {}).items():
            _parse_yaml_group(str(child_name), child_data or {}, data, parent=group_name)


def parse_yaml_inventory(path: Path) -> InventoryData:
    """Parse un fichier d'inventaire au format YAML Ansible."""
    data = InventoryData()
    raw = load_yaml_file(path)

    if not raw:
        log.warning("Fichier YAML d'inventaire vide : %s", path)
        return data

    # Le fichier peut commencer directement par 'all' ou par plusieurs groupes racine
    if "all" in raw:
        data.groups["all"] = GroupData(name="all")
        _parse_yaml_group("all", raw["all"], data, parent=None)
    else:
        data.groups["all"] = GroupData(name="all")
        for group_name, group_data in raw.items():
            _parse_yaml_group(str(group_name), group_data or {}, data, parent="all")

    # ungrouped
    if "ungrouped" not in data.groups:
        data.groups["ungrouped"] = GroupData(name="ungrouped", parents=["all"])
        if "ungrouped" not in data.groups["all"].children:
            data.groups["all"].children.append("ungrouped")

    # Hosts sans groupe → ungrouped
    for host in data.hosts.values():
        if not host.groups:
            host.groups.append("ungrouped")
            data.groups["ungrouped"].hosts.append(host.name)

    return data


# ---------------------------------------------------------------------------
# Chargement des host_vars/ et group_vars/
# ---------------------------------------------------------------------------

def load_vars_directory(vars_dir: Path, entity_type: str) -> dict:
    """
    Charge un répertoire host_vars/ ou group_vars/.
    Supporte :
      - vars_dir/<name>.yaml        (fichier unique)
      - vars_dir/<name>.yml         (fichier unique)
      - vars_dir/<name>/            (répertoire, merge de tous les .yaml/.yml)
    Retourne un dict { entity_name: vars_dict }.
    """
    result = {}

    if not vars_dir.exists():
        return result

    for entry in sorted(vars_dir.iterdir()):
        name = entry.stem  # node1 depuis node1.yaml ou node1/

        if entry.is_file() and entry.suffix in (".yaml", ".yml"):
            vars_data = load_yaml_file(entry)
            if vars_data:
                result[name] = vars_data

        elif entry.is_dir():
            merged = {}
            for subfile in sorted(entry.iterdir()):
                if subfile.is_file() and subfile.suffix in (".yaml", ".yml"):
                    sub_data = load_yaml_file(subfile)
                    if sub_data:
                        merged = merge_dicts(merged, sub_data, f"{entity_type}/{name}/{subfile.name}")
            if merged:
                result[name] = merged

    return result


# ---------------------------------------------------------------------------
# Détection et chargement de la source
# ---------------------------------------------------------------------------

def detect_and_load(source_dir: Path) -> InventoryData:
    """
    Détecte le format de l'inventaire source et charge tout.
    Supporte :
      - Un fichier INI (hosts, hosts.ini, inventory, inventory.ini)
      - Un fichier YAML (hosts.yaml, hosts.yml, inventory.yaml, inventory.yml)
      - Un répertoire avec plusieurs fichiers (INI et/ou YAML mélangés)
    """
    data = InventoryData()

    ini_candidates = ["hosts", "hosts.ini", "inventory", "inventory.ini"]
    yaml_candidates = ["hosts.yaml", "hosts.yml", "inventory.yaml", "inventory.yml"]

    inventory_files = []

    # Cherche des fichiers d'inventaire connus à la racine
    for name in ini_candidates:
        p = source_dir / name
        if p.exists() and p.is_file():
            inventory_files.append(("ini", p))

    for name in yaml_candidates:
        p = source_dir / name
        if p.exists() and p.is_file():
            inventory_files.append(("yaml", p))

    # Parcourt aussi les fichiers à la racine non listés explicitement
    for p in sorted(source_dir.iterdir()):
        if p.is_file() and p.name not in [f for _, f in [(None, Path(source_dir / n))
                                           for n in ini_candidates + yaml_candidates]]:
            if p.suffix in (".yaml", ".yml"):
                # Vérifie que ce n'est pas déjà dans la liste
                if not any(str(existing) == str(p) for _, existing in inventory_files):
                    inventory_files.append(("yaml", p))
            elif p.suffix in ("", ".ini", ".cfg"):
                if not any(str(existing) == str(p) for _, existing in inventory_files):
                    # Heuristique : contient-il des sections INI ?
                    with open(p, "r", encoding="utf-8") as f:
                        content = f.read()
                    if re.search(r"^\[.+\]", content, re.MULTILINE):
                        inventory_files.append(("ini", p))

    # Cherche aussi dans cluster/ (format BlueBanquise)
    cluster_dir = source_dir / "cluster"
    if cluster_dir.exists() and cluster_dir.is_dir():
        for p in sorted(cluster_dir.iterdir()):
            if not p.is_file():
                continue
            if not any(str(existing) == str(p) for _, existing in inventory_files):
                if p.suffix in (".yaml", ".yml"):
                    inventory_files.append(("yaml", p))
                elif p.suffix in ("", ".ini", ".cfg"):
                    with open(p, "r", encoding="utf-8") as f:
                        content = f.read()
                    if re.search(r"^\[.+\]", content, re.MULTILINE):
                        inventory_files.append(("ini", p))

    if not inventory_files:
        log.error("Aucun fichier d'inventaire détecté dans : %s", source_dir)
        sys.exit(1)

    # Parse chaque fichier et merge dans data
    for fmt, filepath in inventory_files:
        log.info("Chargement %s : %s", fmt.upper(), filepath)
        if fmt == "ini":
            partial = parse_ini_inventory(filepath)
        else:
            partial = parse_yaml_inventory(filepath)
        _merge_inventory_data(data, partial)

    # Charge host_vars/ et group_vars/
    host_vars_dir = source_dir / "host_vars"
    group_vars_dir = source_dir / "group_vars"

    data.hostvars_files = load_vars_directory(host_vars_dir, "host_vars")
    data.groupvars_files = load_vars_directory(group_vars_dir, "group_vars")

    return data


def _merge_inventory_data(base: InventoryData, partial: InventoryData):
    """Fusionne un InventoryData partiel dans le base."""
    for name, host in partial.hosts.items():
        if name not in base.hosts:
            base.hosts[name] = host
        else:
            for g in host.groups:
                if g not in base.hosts[name].groups:
                    base.hosts[name].groups.append(g)
            base.hosts[name].inline_vars = merge_dicts(
                base.hosts[name].inline_vars, host.inline_vars, name
            )

    for name, group in partial.groups.items():
        if name not in base.groups:
            base.groups[name] = group
        else:
            for p in group.parents:
                if p not in base.groups[name].parents:
                    base.groups[name].parents.append(p)
            for c in group.children:
                if c not in base.groups[name].children:
                    base.groups[name].children.append(c)
            for h in group.hosts:
                if h not in base.groups[name].hosts:
                    base.groups[name].hosts.append(h)
            base.groups[name].inline_vars = merge_dicts(
                base.groups[name].inline_vars, group.inline_vars, name
            )


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------

def validate(data: InventoryData) -> bool:
    """
    Vérifie la cohérence des données avant écriture.
    Retourne True si tout est valide, False sinon (après avoir loggué les erreurs).
    """
    valid = True

    # Hosts dans hostvars_files mais absents de l'inventaire
    for hostname in list(data.hostvars_files.keys()):
        if hostname not in data.hosts:
            log.error(
                "Fichier host_vars/%s.yaml ignoré : le host '%s' "
                "n'existe pas dans l'inventaire.",
                hostname, hostname
            )
            del data.hostvars_files[hostname]
            valid = False

    # Groupes dans groupvars_files mais absents de l'inventaire (warning, pas erreur bloquante)
    for groupname in list(data.groupvars_files.keys()):
        if groupname not in data.groups:
            log.warning(
                "Fichier group_vars/%s.yaml ignoré : le groupe '%s' "
                "n'existe pas dans l'inventaire.",
                groupname, groupname
            )
            del data.groupvars_files[groupname]

    return valid


# ---------------------------------------------------------------------------
# Écriture de la structure ansible_query
# ---------------------------------------------------------------------------

def build_nodes_yaml(data: InventoryData) -> dict:
    """
    Construit le dict représentant nodes.yaml au format Ansible natif.
    """
    def build_group_node(group_name: str) -> dict:
        group = data.groups[group_name]
        node = {}

        if group.children:
            node["children"] = {}
            for child in group.children:
                node["children"][child] = build_group_node(child)

        if group.hosts:
            node["hosts"] = {h: None for h in group.hosts}

        return node or None

    return {"all": build_group_node("all")}


def write_output(data: InventoryData, output_dir: Path):
    """Écrit la structure ansible_query dans output_dir."""

    # Création des répertoires
    hostvars_dir = output_dir / "hostvars"
    groupvars_dir = output_dir / "groupvars"
    output_dir.mkdir()
    hostvars_dir.mkdir()
    groupvars_dir.mkdir()

    # --- nodes.yaml ---
    nodes_path = output_dir / "nodes.yaml"
    nodes_data = build_nodes_yaml(data)
    with open(nodes_path, "w", encoding="utf-8") as f:
        yaml.dump(nodes_data, f)
    log.info("Écrit : %s", nodes_path)

    # --- hostvars/<hostname>.yaml ---
    # Merge : inline_vars + hostvars_files
    for hostname, host in data.hosts.items():
        combined = merge_dicts(
            data.hostvars_files.get(hostname, {}),
            host.inline_vars,
            hostname
        )
        if combined:
            out_path = hostvars_dir / f"{hostname}.yaml"
            with open(out_path, "w", encoding="utf-8") as f:
                yaml.dump(combined, f)
            log.info("Écrit : %s", out_path)

    # --- groupvars/<groupname>/<groupname>.yaml ---
    # Merge : inline_vars + groupvars_files
    for groupname, group in data.groups.items():
        combined = merge_dicts(
            data.groupvars_files.get(groupname, {}),
            group.inline_vars,
            groupname
        )
        if combined:
            group_subdir = groupvars_dir / groupname
            group_subdir.mkdir(exist_ok=True)
            out_path = group_subdir / f"{groupname}.yaml"
            with open(out_path, "w", encoding="utf-8") as f:
                yaml.dump(combined, f)
            log.info("Écrit : %s", out_path)


# ---------------------------------------------------------------------------
# Point d'entrée
# ---------------------------------------------------------------------------

def main():
    import argparse

    parser = argparse.ArgumentParser(
        prog="convert_inventory",
        description=(
            "Convertit un inventaire Ansible existant (INI ou YAML, avec host_vars/ et group_vars/) "
            "vers la structure attendue par ansible_query."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Exemples :\n"
            "  python convert_inventory.py /chemin/vers/mon/inventory\n"
            "  python convert_inventory.py ./inventaires/prod ./inventory_cible\n\n"
            "Structure produite :\n"
            "  <OUTPUT_DIR>/\n"
            "    nodes.yaml                          # hosts et groupes\n"
            "    hostvars/<host>.yaml                # variables par host\n"
            "    groupvars/<group>/<group>.yaml      # variables par groupe\n\n"
            "Codes de sortie :\n"
            "  0  Conversion réussie sans erreur\n"
            "  1  Erreur bloquante (répertoire cible existant, source introuvable)\n"
            "  2  Conversion terminée avec des erreurs non bloquantes\n"
        )
    )
    parser.add_argument(
        "source",
        metavar="INVENTORY_SOURCE",
        help="Chemin vers le répertoire d'inventaire Ansible source"
    )
    parser.add_argument(
        "output",
        metavar="OUTPUT_DIR",
        nargs="?",
        default=None,
        help="Répertoire de sortie (défaut : ./inventory)"
    )

    args = parser.parse_args()
    source_dir = Path(args.source).resolve()

    if not source_dir.exists() or not source_dir.is_dir():
        log.error("Le chemin source n'existe pas ou n'est pas un répertoire : %s", source_dir)
        sys.exit(1)

    output_dir = Path(args.output).resolve() if args.output else Path.cwd() / "inventory"

    if output_dir.exists():
        log.error(
            "Le répertoire de sortie existe déjà : %s. "
            "Supprimez-le ou spécifiez un autre répertoire.",
            output_dir
        )
        sys.exit(1)

    log.info("Source : %s", source_dir)
    log.info("Destination : %s", output_dir)

    # Chargement
    data = detect_and_load(source_dir)

    # Validation
    is_valid = validate(data)
    if not is_valid:
        log.warning(
            "Des erreurs ont été détectées (voir ci-dessus). "
            "La conversion continue avec les données valides."
        )

    # Écriture
    write_output(data, output_dir)

    log.info("Conversion terminée.")
    if not is_valid:
        log.warning("Conversion terminée avec des erreurs — vérifiez les messages ci-dessus.")
        sys.exit(2)


if __name__ == "__main__":
    main()
