"""Read/write Mod Organizer 2 category catalogs and map them by name.

MO2 category ids are instance-local. They must never be copied blindly into
another MO2 instance or into Vortex. This module resolves names and parent
chains, then allocates target-local ids while preserving existing categories.
"""
# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

import configparser
import logging
import os
import shutil
import tempfile
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any


# MO2's built-in category catalog (from CategoryFactory::loadDefaultCategories).
# The upstream source currently assigns ID 39 to both "Voice" and "Tattoos";
# when materializing a missing catalog, keep Voice=39 and give Tattoos the next
# free ID so the persisted file remains unambiguous and loadable.
_DEFAULT_MO2_CATEGORIES: tuple[tuple[int, str, int], ...] = (
    (1, "Animations", 0), (52, "Poses", 1),
    (2, "Armour", 0), (53, "Power Armor", 2),
    (3, "Audio", 0), (38, "Music", 0), (39, "Voice", 0),
    (5, "Clothing", 0), (41, "Jewelry", 5), (42, "Backpacks", 5),
    (6, "Collectables", 0), (28, "Companions", 0),
    (7, "Creatures, Mounts, & Vehicles", 0), (8, "Factions", 0),
    (9, "Gameplay", 0), (27, "Combat", 9), (43, "Crafting", 9),
    (48, "Overhauls", 9), (49, "Perks", 9), (54, "Radio", 9),
    (55, "Shouts", 9), (22, "Skills & Levelling", 9),
    (58, "Weather & Lighting", 9), (44, "Equipment", 43),
    (45, "Home/Settlement", 43), (10, "Body, Face, & Hair", 0),
    (59, "Tattoos", 10), (40, "Character Presets", 0),
    (11, "Items", 0), (32, "Mercantile", 0), (37, "Ammo", 11),
    (19, "Weapons", 11), (36, "Weapon & Armour Sets", 11),
    (23, "Player Homes", 0), (25, "Castles & Mansions", 23),
    (51, "Settlements", 23), (12, "Locations", 0), (4, "Cities", 12),
    (31, "Landscape Changes", 0), (29, "Environment", 0),
    (30, "Immersion", 0), (20, "Magic", 0), (21, "Models & Textures", 0),
    (33, "Modders resources", 0), (13, "NPCs", 0), (24, "Bugfixes", 0),
    (14, "Patches", 24), (35, "Utilities", 0), (26, "Cheats", 0),
    (15, "Quests", 0), (16, "Races & Classes", 0), (34, "Stealth", 0),
    (17, "UI", 0), (18, "Visuals", 0), (50, "Pip-Boy", 18),
    (46, "Shader Presets", 0), (47, "Miscellaneous", 0),
)


@dataclass
class Mo2Category:
    id: int
    name: str
    parent_id: int = 0
    nexus_ids: list[int] = field(default_factory=list)


@dataclass
class Mo2CategoryStore:
    data_dir: Path
    categories: dict[int, Mo2Category]
    nexus_mappings: list[tuple[int, str, int]] = field(default_factory=list)
    categories_file_existed: bool = False
    nexus_file_existed: bool = False
    modified: bool = False
    created_count: int = 0
    reused_count: int = 0

    @classmethod
    def open(cls, instance_root: Path, mods_dir: Path, logger: logging.Logger) -> "Mo2CategoryStore":
        data_dir = resolve_mo2_data_dir(instance_root, mods_dir, logger)
        categories_file = data_dir / "categories.dat"
        nexus_file = data_dir / "nexuscatmap.dat"
        categories: dict[int, Mo2Category] = {0: Mo2Category(0, "None", 0, [])}
        # Current MO2 writes Nexus mappings to nexuscatmap.dat, while existing
        # installations may still contain Nexus IDs embedded in four-column rows.
        # Load both; explicit nexuscatmap.dat rows override embedded placeholders.
        nexus_mapping_by_id: dict[int, tuple[int, str, int]] = {}
        categories_exists = categories_file.is_file()
        nexus_exists = nexus_file.is_file()

        if categories_exists:
            for line_number, raw_line in enumerate(categories_file.read_text(encoding="utf-8-sig", errors="replace").splitlines(), 1):
                line = raw_line.strip("\r\n")
                if not line:
                    continue
                cells = line.split("|")
                nexus_ids: list[int] = []
                if len(cells) == 3:
                    id_text, name, parent_text = cells
                elif len(cells) == 4:
                    id_text, name, nexus_text, parent_text = cells
                    for item in nexus_text.split(","):
                        try:
                            if item.strip():
                                nexus_ids.append(int(item.strip()))
                        except ValueError:
                            logger.warning("Ignoring invalid Nexus category id in %s line %d: %r", categories_file, line_number, item)
                else:
                    logger.warning("Ignoring malformed MO2 category row in %s line %d (%d fields)", categories_file, line_number, len(cells))
                    continue
                try:
                    category_id = int(id_text.strip())
                    parent_id = int(parent_text.strip() or "0")
                except ValueError:
                    logger.warning("Ignoring MO2 category row with nonnumeric id/parent in %s line %d", categories_file, line_number)
                    continue
                clean_name = name.strip()
                if category_id <= 0 or not clean_name:
                    continue
                categories[category_id] = Mo2Category(category_id, clean_name, max(0, parent_id), nexus_ids)
                for nexus_id in nexus_ids:
                    nexus_mapping_by_id[nexus_id] = (category_id, "Unknown", nexus_id)

        if not categories_exists:
            # MO2 itself loads its built-in categories when categories.dat is
            # absent. Mirror that catalog in memory so that creating a custom
            # category never replaces the user's default taxonomy with only a
            # handful of imported entries.
            for category_id, name, parent_id in _DEFAULT_MO2_CATEGORIES:
                categories[category_id] = Mo2Category(category_id, name, parent_id, [])
            logger.info("MO2 categories.dat is absent; loaded %d built-in categories for safe merge",
                        len(_DEFAULT_MO2_CATEGORIES))

        if nexus_exists:
            for line_number, raw_line in enumerate(nexus_file.read_text(encoding="utf-8-sig", errors="replace").splitlines(), 1):
                if not raw_line.strip():
                    continue
                cells = raw_line.split("|")
                if len(cells) != 3:
                    logger.warning("Ignoring malformed MO2 Nexus category mapping in %s line %d", nexus_file, line_number)
                    continue
                try:
                    category_id, nexus_id = int(cells[0].strip()), int(cells[2].strip())
                except ValueError:
                    logger.warning("Ignoring nonnumeric MO2 Nexus category mapping in %s line %d", nexus_file, line_number)
                    continue
                nexus_mapping_by_id[nexus_id] = (category_id, cells[1].strip(), nexus_id)
                if category_id in categories and nexus_id not in categories[category_id].nexus_ids:
                    categories[category_id].nexus_ids.append(nexus_id)

        nexus_mappings = list(nexus_mapping_by_id.values())
        logger.info(
            "MO2 category catalog loaded: data_dir=%s categories=%d categories_file=%s nexus_mappings=%d",
            data_dir, max(0, len(categories) - 1), categories_exists, len(nexus_mappings),
        )
        if not categories_exists:
            logger.info("MO2 categories.dat is not present; MO2 will use its built-in category catalog until a custom merge is saved: %s", data_dir)
        return cls(data_dir, categories, nexus_mappings, categories_exists, nexus_exists)

    def nexus_names(self) -> dict[str, str]:
        """Return the Nexus categories which MO2 knows, as ``{Nexus ID: name}``."""
        return {str(nexus_id): name for _category_id, name, nexus_id in self.nexus_mappings
                if nexus_id > 0 and name and name != "Unknown"}

    def id_for_nexus(self, nexus_id: str) -> int | None:
        """Return the MO2 category which belongs to a Nexus category."""
        return next((category_id for category_id, _name, known in self.nexus_mappings
                     if category_id > 0 and category_id in self.categories and str(known) == nexus_id), None)

    def path_for_id(self, category_id: Any, logger: logging.Logger | None = None) -> list[dict[str, Any]]:
        """Return a root-to-leaf hierarchy for a source-local category id."""
        try:
            current_id = int(str(category_id).strip())
        except (TypeError, ValueError):
            return []
        if current_id <= 0 or current_id not in self.categories:
            return []
        chain: list[Mo2Category] = []
        seen: set[int] = set()
        while current_id > 0:
            if current_id in seen:
                if logger:
                    logger.warning("Cycle detected in MO2 category hierarchy at id=%d; truncating category path", current_id)
                return []
            seen.add(current_id)
            category = self.categories.get(current_id)
            if category is None:
                if logger:
                    logger.warning("MO2 category or parent id=%d is missing; category path cannot be mapped safely", current_id)
                return []
            chain.append(category)
            current_id = category.parent_id
        chain.reverse()
        return [
            {
                "id": str(item.id),
                "name": item.name,
                "parentId": str(item.parent_id),
                "nexusIds": list(item.nexus_ids),
            }
            for item in chain
        ]

    def ensure_path(self, raw_path: Any, logger: logging.Logger | None = None) -> int | None:
        """Resolve or create a category path and return the target-local id."""
        path = normalize_category_path(raw_path)
        if not path:
            return None
        parent_id = 0
        result_id: int | None = None
        for element in path:
            name = str(element.get("name") or "").strip()
            if not name or "|" in name or "\n" in name or "\r" in name:
                if logger:
                    logger.warning("Cannot map unsupported/empty MO2 category name: %r", name)
                return None
            match = next((item for item in self.categories.values()
                          if item.id > 0 and item.parent_id == parent_id
                          and item.name.casefold() == name.casefold()), None)
            if match is not None:
                result_id = match.id
                parent_id = match.id
                self.reused_count += 1
                # If MO2 has no categories.dat, its built-in catalog only exists
                # in memory. Once an imported meta.ini references one of those
                # target-local IDs, persist the catalog so IDs remain resolvable
                # on the next MO2 start (including the safely disambiguated
                # built-in "Tattoos" category).
                if not self.categories_file_existed:
                    self.modified = True
                continue
            new_id = max(self.categories.keys(), default=0) + 1
            while new_id in self.categories:
                new_id += 1
            nexus_ids: list[int] = []
            for value in element.get("nexusIds", []) if isinstance(element.get("nexusIds"), list) else []:
                try:
                    nexus_id = int(value)
                except (TypeError, ValueError):
                    continue
                if nexus_id > 0 and nexus_id not in nexus_ids:
                    nexus_ids.append(nexus_id)
            self.categories[new_id] = Mo2Category(new_id, name, parent_id, nexus_ids)
            for nexus_id in nexus_ids:
                # Never redirect an existing Nexus mapping during a category merge.
                if not any(existing_nexus_id == nexus_id for _cat_id, _name, existing_nexus_id in self.nexus_mappings):
                    self.nexus_mappings.append((new_id, name, nexus_id))
            self.modified = True
            self.created_count += 1
            result_id = new_id
            parent_id = new_id
            if logger:
                logger.info("Created target MO2 category: id=%d name=%s parent_id=%d", new_id, name, self.categories[new_id].parent_id)
        return result_id

    def save(self, logger: logging.Logger) -> None:
        """Atomically save category definitions and mappings after making backups."""
        if not self.modified:
            return
        self.data_dir.mkdir(parents=True, exist_ok=True)
        categories_file = self.data_dir / "categories.dat"
        nexus_file = self.data_dir / "nexuscatmap.dat"
        categories_text = "".join(
            f"{item.id}|{item.name}|{item.parent_id}\n"
            for item in sorted(self.categories.values(), key=lambda entry: entry.id) if item.id > 0
        )
        nexus_text = "".join(
            f"{category_id}|{name}|{nexus_id}\n"
            for category_id, name, nexus_id in self.nexus_mappings
        )
        backups: dict[Path, Path] = {}
        staged: list[tuple[Path, Path]] = []
        replaced: list[Path] = []
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        try:
            for target, text in ((categories_file, categories_text), (nexus_file, nexus_text)):
                target.parent.mkdir(parents=True, exist_ok=True)
                if target.is_file():
                    backup = target.with_name(f"{target.name}.backup-{stamp}")
                    shutil.copy2(target, backup)
                    backups[target] = backup
                    logger.info("Backed up existing MO2 category data: %s", backup)
                fd, temp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=target.parent)
                os.close(fd)
                temporary = Path(temp_name)
                temporary.write_text(text, encoding="utf-8", newline="")
                staged.append((temporary, target))
            for temporary, target in staged:
                os.replace(temporary, target)
                replaced.append(target)
            logger.info("Saved MO2 category catalog: categories=%d nexus_mappings=%d path=%s",
                        max(0, len(self.categories) - 1), len(self.nexus_mappings), categories_file)
            self.modified = False
        except Exception:
            # Restore replaced originals, and remove newly-created partial files.
            for target in reversed(replaced):
                try:
                    backup = backups.get(target)
                    if backup is not None:
                        shutil.copy2(backup, target)
                    else:
                        target.unlink(missing_ok=True)
                except OSError:
                    logger.exception("Could not restore category file after partial save: %s", target)
            logger.exception("Failed to save MO2 category catalog under %s", self.data_dir)
            raise
        finally:
            for temporary, _target in staged:
                temporary.unlink(missing_ok=True)


def nexus_category_id(record: dict[str, Any]) -> str:
    """Return the Nexus category ID which a mod has or had in Vortex, or "".

    Like Vortex, only the first ID of a list such as "51,1704" counts.
    """
    categories = record.get("categories") if isinstance(record.get("categories"), list) else []
    first = categories[0] if categories and isinstance(categories[0], dict) else {}
    extensions = record.get("extensions") if isinstance(record.get("extensions"), dict) else {}
    vortex = extensions.get("vortex") if isinstance(extensions.get("vortex"), dict) else {}
    values: list[Any] = [first.get("id")] if str(first.get("source") or "").startswith("vortex") else []
    for key in ("sourceCategoryIds", "unresolvedCategoryIds"):
        ids = vortex.get(key)
        values.extend(ids[:1] if isinstance(ids, list) else [])
    texts = (str(value).split(",")[0].strip() for value in values)
    return next((text for text in texts if text.isdigit()), "")


def normalize_category_path(raw_path: Any) -> list[dict[str, Any]]:
    """Accept a source hierarchy path or one category object with parentName."""
    if isinstance(raw_path, dict):
        path = raw_path.get("path")
        if isinstance(path, list):
            candidates = path
        else:
            candidates = []
            parent_name = raw_path.get("parentName")
            if parent_name:
                candidates.append({"name": parent_name})
            candidates.append(raw_path)
    elif isinstance(raw_path, list):
        candidates = raw_path
    else:
        return []
    result: list[dict[str, Any]] = []
    for item in candidates:
        if not isinstance(item, dict) or not str(item.get("name") or "").strip():
            continue
        result.append({
            "id": item.get("id"),
            "name": str(item.get("name")).strip(),
            "nexusIds": item.get("nexusIds") if isinstance(item.get("nexusIds"), list) else [],
        })
    return result


def _normal_path(value: str | Path) -> str:
    try:
        return os.path.normcase(str(Path(value).expanduser().resolve()))
    except OSError:
        return os.path.normcase(os.path.abspath(os.path.expandvars(str(value))))


def _ini_points_to_mods_dir(ini_path: Path, mods_dir: Path) -> bool:
    if not ini_path.is_file():
        return False
    parser = configparser.ConfigParser(interpolation=None)
    parser.optionxform = str.lower
    try:
        parser.read(ini_path, encoding="utf-8-sig")
    except (OSError, configparser.Error):
        return False
    values: list[tuple[str, str]] = []
    for section in parser.sections():
        for key, value in parser.items(section):
            values.append((key.casefold(), str(value).strip().strip('"')))
    base_dir = None
    for key, value in values:
        if key in {"base_directory", "basedirectory", "base_dir"} and value:
            base_dir = value
            break
    expected = _normal_path(mods_dir)
    for key, value in values:
        if "mod" not in key or not value:
            continue
        expanded = os.path.expandvars(value).replace("%BASE_DIR%", base_dir or "")
        expanded = expanded.replace("%base_dir%", base_dir or "")
        candidate = Path(expanded)
        if not candidate.is_absolute():
            candidate = ini_path.parent / candidate
        if _normal_path(candidate) == expected:
            return True
    # Some MO2 builds store the configured value in a case-normalized raw line.
    try:
        raw = ini_path.read_text(encoding="utf-8-sig", errors="replace").replace("/", "\\").casefold()
        return str(mods_dir.resolve()).replace("/", "\\").casefold() in raw
    except OSError:
        return False


def resolve_mo2_data_dir(instance_root: Path, mods_dir: Path, logger: logging.Logger | None = None) -> Path:
    """Find categories.dat for a portable or global MO2 instance.

    Global instances can keep their per-instance data below LocalAppData even
    when the mods/profiles directories have been configured elsewhere. We
    identify that data directory by the instance's ModOrganizer.ini paths.
    """
    root = Path(instance_root).expanduser().resolve()
    # A directly present catalog is authoritative (portable or configured data
    # directory). Otherwise check global-instance metadata even when the chosen
    # mods/profiles root also contains a ModOrganizer.ini: for global instances,
    # MO2 keeps its per-instance dataPath under LocalAppData.
    if (root / "categories.dat").is_file():
        return root
    local_app_data = os.environ.get("LOCALAPPDATA")
    if local_app_data:
        global_root = Path(local_app_data) / "ModOrganizer"
        matches: list[Path] = []
        try:
            candidates = [item for item in global_root.iterdir() if item.is_dir()]
        except OSError:
            candidates = []
        for candidate in candidates:
            ini_path = candidate / "ModOrganizer.ini"
            if _ini_points_to_mods_dir(ini_path, mods_dir):
                matches.append(candidate)
        if len(matches) == 1:
            if logger:
                logger.info("Resolved global MO2 category data directory through ModOrganizer.ini: %s", matches[0])
            return matches[0]
        if len(matches) > 1 and logger:
            logger.warning("Multiple global MO2 instances reference the same mods directory; using instance root %s", root)
    if (root / "ModOrganizer.ini").is_file():
        return root
    return root
