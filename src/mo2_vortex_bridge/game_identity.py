"""Resolve MO2 Nexus domains and Vortex internal game IDs from source metadata.

The Nexus domain and Vortex's internal game ID are separate concepts. A few
Vortex game variants intentionally share a Nexus domain (notably Skyrim VR and
Fallout 4 VR), so keep both values explicit in this table.
"""
# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Any


@dataclass(frozen=True)
class GameIdentity:
    """The two manager-specific identifiers for one game."""

    domain: str
    vortex_id: str
    display_name: str | None = None


# Canonical Nexus domain -> default Vortex internal game ID.
# Variant-specific IDs (e.g. Skyrim VR) are handled by _ALIAS_IDENTITIES.
_DOMAIN_TO_VORTEX_ID = {
    "skyrimspecialedition": "skyrimse",
    "skyrim": "skyrim",
    "newvegas": "falloutnv",
    "fallout4": "fallout4",
    "fallout3": "fallout3",
    "oblivion": "oblivion",
    "morrowind": "morrowind",
    "starfield": "starfield",
    "cyberpunk2077": "cyberpunk2077",
    "enderal": "enderal",
    "enderalspecialedition": "enderal",
    "dragonage": "dragonage",
    "darkestdungeon": "darkestdungeon",
    "darksouls": "darksouls",
    "divinityoriginalsin2": "divinityoriginalsin2",
    "kerbalspaceprogram": "kerbalspaceprogram",
    "kingdomcomedeliverance": "kingdomcomedeliverance",
    "mountandblade2bannerlord": "mountandblade2bannerlord",
    "nomanssky": "nomanssky",
    "stardewvalley": "stardewvalley",
    "witcher3": "witcher3",
    "valheim": "valheim",
    "elderscrollsonline": "teso",
}


def _identity(domain: str, vortex_id: str, name: str) -> GameIdentity:
    return GameIdentity(domain=domain, vortex_id=vortex_id, display_name=name)


# Accepted names and IDs as they may appear in ModOrganizer.ini or Vortex
# metadata. These entries are based on MO2's supported-game documentation and
# Vortex's game extension IDs. Unlisted valid slugs still use the conservative
# same-slug fallback below.
_ALIAS_IDENTITIES: dict[str, GameIdentity] = {}


def _add_aliases(identity: GameIdentity, *aliases: str) -> None:
    for alias in aliases:
        _ALIAS_IDENTITIES[alias.casefold()] = identity


_add_aliases(_identity("skyrim", "skyrim", "Skyrim Legendary Edition"),
             "skyrim", "skyrim le", "skyrimle", "skyrim legendary edition",
             "the elder scrolls v: skyrim", "the elder scrolls v skyrim",
             "tes v: skyrim", "tesv", "the elder scrolls v")
_add_aliases(_identity("skyrimspecialedition", "skyrimse", "Skyrim Special Edition"),
             "skyrimspecialedition", "skyrimse", "skyrim special edition", "skyrim se",
             "the elder scrolls v: skyrim special edition",
             "the elder scrolls v skyrim special edition")
_add_aliases(_identity("skyrimspecialedition", "skyrimvr", "Skyrim VR"),
             "skyrimvr", "skyrim vr", "the elder scrolls v: skyrim vr")
_add_aliases(_identity("fallout4", "fallout4", "Fallout 4"), "fallout4", "fallout 4")
_add_aliases(_identity("fallout4", "fallout4vr", "Fallout 4 VR"),
             "fallout4vr", "falloutvr", "fallout 4 vr", "fallout 4 virtual reality")
_add_aliases(_identity("newvegas", "falloutnv", "Fallout: New Vegas"),
             "newvegas", "falloutnv", "fallout nv", "fallout new vegas",
             "fallout: new vegas", "new vegas", "new vegas ru", "newvegas_ru",
             "tale of two wastelands", "taleoftwowastelands", "ttw")
_add_aliases(_identity("fallout3", "fallout3", "Fallout 3"), "fallout3", "fallout 3", "fallout 3 goty")
_add_aliases(_identity("oblivion", "oblivion", "The Elder Scrolls IV: Oblivion"),
             "oblivion", "the elder scrolls iv: oblivion", "the elder scrolls iv oblivion")
_add_aliases(_identity("morrowind", "morrowind", "The Elder Scrolls III: Morrowind"),
             "morrowind", "the elder scrolls iii: morrowind")
_add_aliases(_identity("starfield", "starfield", "Starfield"), "starfield")
_add_aliases(_identity("cyberpunk2077", "cyberpunk2077", "Cyberpunk 2077"),
             "cyberpunk2077", "cyberpunk 2077", "cyberpunk")
_add_aliases(_identity("enderal", "enderal", "Enderal: Forgotten Stories"),
             "enderal", "enderal forgotten stories")
_add_aliases(_identity("enderalspecialedition", "enderal", "Enderal: Forgotten Stories (Special Edition)"),
             "enderal_se", "enderal se", "enderal special edition",
             "enderal: forgotten stories special edition")

# Additional games supported by MO2 (including basic support) for which a
# matching Vortex game extension / game ID is available.
_add_aliases(_identity("dragonage", "dragonage", "Dragon Age: Origins"),
             "dragonage", "dragon age origins", "dragon age: origins")
_add_aliases(_identity("darkestdungeon", "darkestdungeon", "Darkest Dungeon"),
             "darkestdungeon", "darkest dungeon")
_add_aliases(_identity("darksouls", "darksouls", "Dark Souls"), "darksouls", "dark souls")
_add_aliases(_identity("divinityoriginalsin2", "divinityoriginalsin2", "Divinity: Original Sin 2"),
             "divinityoriginalsin2", "divinity original sin 2", "divinity: original sin 2")
_add_aliases(_identity("kerbalspaceprogram", "kerbalspaceprogram", "Kerbal Space Program"),
             "kerbalspaceprogram", "kerbal space program", "ksp")
_add_aliases(_identity("kingdomcomedeliverance", "kingdomcomedeliverance", "Kingdom Come: Deliverance"),
             "kingdomcomedeliverance", "kingdom come deliverance", "kingdom come: deliverance")
_add_aliases(_identity("mountandblade2bannerlord", "mountandblade2bannerlord", "Mount & Blade II: Bannerlord"),
             "mountandblade2bannerlord", "mount and blade ii bannerlord",
             "mount & blade ii: bannerlord", "mount and blade 2 bannerlord", "bannerlord")
_add_aliases(_identity("nomanssky", "nomanssky", "No Man's Sky"),
             "nomanssky", "no mans sky", "no man's sky")
_add_aliases(_identity("stardewvalley", "stardewvalley", "Stardew Valley"),
             "stardewvalley", "stardew valley")
_add_aliases(_identity("witcher3", "witcher3", "The Witcher 3: Wild Hunt"),
             "witcher3", "witcher 3", "the witcher 3", "the witcher 3: wild hunt")
_add_aliases(_identity("valheim", "valheim", "Valheim"), "valheim")
_add_aliases(_identity("elderscrollsonline", "teso", "The Elder Scrolls Online"),
             "teso", "elderscrollsonline", "the elder scrolls online", "elder scrolls online")


_DISPLAY_ALIASES = {key: identity.domain for key, identity in _ALIAS_IDENTITIES.items()}
_DOMAIN_DISPLAY_NAMES = {
    identity.domain: identity.display_name
    for identity in _ALIAS_IDENTITIES.values()
    if identity.domain not in {"skyrimspecialedition", "fallout4"}
}
_DOMAIN_DISPLAY_NAMES.update({
    "skyrimspecialedition": "Skyrim Special Edition",
    "fallout4": "Fallout 4",
})

_ID_TO_DOMAIN = {
    identity.vortex_id: identity.domain for identity in _ALIAS_IDENTITIES.values()
}
# Explicitly include canonical IDs where aliases share a Nexus domain.
_ID_TO_DOMAIN.update({
    "skyrim": "skyrim",
    "skyrimse": "skyrimspecialedition",
    "skyrimvr": "skyrimspecialedition",
    "fallout4": "fallout4",
    "fallout4vr": "fallout4",
    "falloutvr": "fallout4",
    "falloutnv": "newvegas",
    "fallout3": "fallout3",
    "enderal": "enderal",
})


def _normalized_text(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip().casefold()
    return text or None


def normalize_game_domain(value: Any) -> str | None:
    """Normalize an MO2 game name/domain into a Nexus domain slug."""
    text = _normalized_text(value)
    if text is None:
        return None
    known = _ALIAS_IDENTITIES.get(text)
    if known is not None:
        return known.domain
    # MO2's gameName in ModOrganizer.ini can already be a domain-like slug.
    if re.fullmatch(r"[a-z0-9_.-]{2,80}", text):
        return text
    return None


# Values that only name the Nexus game of a single mod; no profile belongs to them.
_MOD_ONLY_DOMAINS = {"enderalse": "enderalspecialedition", "enderalspecialedition": "enderalspecialedition",
                     "site": "site"}
# The short game names that MO2 writes as ``gameName`` into the meta.ini of a mod.
_MO2_GAME_NAMES = {
    "skyrim": "Skyrim", "skyrimspecialedition": "SkyrimSE", "fallout3": "Fallout3", "fallout4": "Fallout4",
    "newvegas": "FalloutNV", "oblivion": "Oblivion", "morrowind": "Morrowind", "starfield": "Starfield",
    "enderal": "Enderal", "enderalspecialedition": "EnderalSE",
}


def _known_mod_domain(value: Any) -> str | None:
    text = _normalized_text(value)
    known = _ALIAS_IDENTITIES.get(text or "")
    return known.domain if known is not None else _MOD_ONLY_DOMAINS.get(text or "")


def mod_nexus_domain(profile_game: Any, *candidates: Any) -> str | None:
    """Return the Nexus domain of a mod that comes from another game than its profile.

    A Skyrim Special Edition profile can contain mods of Skyrim. Their Nexus IDs
    are only valid together with that game. The first known candidate decides;
    ``None`` means that the mod belongs to the game of the profile.
    """
    own = next((domain for value in candidates if (domain := _known_mod_domain(value))), None)
    return own if own != (_known_mod_domain(profile_game) or normalize_game_domain(profile_game)) else None


def vortex_mod_nexus_domain(profile_game: Any, mod_id: Any, attributes: Any, download: Any) -> str | None:
    """Return the other Nexus game of a Vortex mod; only data about this mod ID counts."""
    def part(value: Any, *keys: str) -> dict[str, Any]:
        for key in keys:
            value = value.get(key) if isinstance(value, dict) else None
        return value if isinstance(value, dict) else {}

    wanted = str(mod_id or "").strip()
    if not wanted.isdigit() or int(wanted) <= 0:
        return None
    ids, meta = part(download, "modInfo", "nexus", "ids"), part(download, "modInfo", "meta")
    attributes = part(attributes)
    return mod_nexus_domain(
        profile_game,
        ids.get("gameId") if str(ids.get("modId")) == wanted else None,
        meta.get("domainName") if str(part(meta, "details").get("modId")) == wanted else None,
        attributes.get("downloadGame") if str(attributes.get("modId") or wanted) == wanted else None,
    )


def record_nexus_domain(record: Any, profile_game: Any) -> str | None:
    """Return the Nexus domain of an exported mod if it differs from the game of its profile."""
    def part(value: Any, key: str) -> dict[str, Any]:
        value = value.get(key) if isinstance(value, dict) else None
        return value if isinstance(value, dict) else {}

    identifiers, extensions = part(record, "identifiers"), part(record, "extensions")
    mod_id = identifiers.get("nexusModId")
    if not str(mod_id or "").isdigit() or int(mod_id) <= 0:
        return None
    if identifiers.get("nexusGameDomain"):
        return mod_nexus_domain(profile_game, identifiers["nexusGameDomain"])
    archive = part(part(extensions, "wabbajack"), "downloadReference")
    if str(archive.get("kind") or "").casefold() == "nexus":
        from .wabbajack_downloads import nexus_domain
        return mod_nexus_domain(profile_game, nexus_domain(archive.get("game")))
    vortex = part(extensions, "vortex")
    return vortex_mod_nexus_domain(
        profile_game, mod_id, vortex.get("modAttributes"), vortex.get("downloadMetadata"))


def mo2_game_name(domain: Any) -> str | None:
    """Return the ``gameName`` MO2 uses for a Nexus domain, or nothing for a game it does not know."""
    return _MO2_GAME_NAMES.get(str(domain or ""))


def vortex_id_for_domain(domain: str) -> str:
    """Return the mapped Vortex ID for a known domain or game alias."""
    text = _normalized_text(domain)
    if text is None:
        raise ValueError(f"Cannot resolve a Vortex game ID from MO2 game value {domain!r}.")
    known = _ALIAS_IDENTITIES.get(text)
    if known is not None:
        return known.vortex_id
    normalized = normalize_game_domain(domain)
    if normalized is None:
        raise ValueError(f"Cannot resolve a Vortex game ID from MO2 game value {domain!r}.")
    return _DOMAIN_TO_VORTEX_ID.get(normalized, normalized)


def identity_from_mo2(value: Any) -> GameIdentity:
    """Build both IDs from the source MO2 instance's configured game."""
    text = _normalized_text(value)
    if text is None:
        raise ValueError(
            "The game could not be identified from the selected MO2 instance. "
            "Check the game configured in ModOrganizer.ini and scan the source again."
        )
    known = _ALIAS_IDENTITIES.get(text)
    if known is not None:
        return known
    domain = normalize_game_domain(value)
    if domain is None:
        raise ValueError(
            "The game could not be identified from the selected MO2 instance. "
            "Check the game configured in ModOrganizer.ini and scan the source again."
        )
    return GameIdentity(
        domain=domain,
        vortex_id=_DOMAIN_TO_VORTEX_ID.get(domain, domain),
        display_name=_DOMAIN_DISPLAY_NAMES.get(domain) or str(value).strip(),
    )


def identity_from_vortex(game_id: Any, metadata: Any = None) -> GameIdentity:
    """Build both IDs from the selected Vortex game and its discovered metadata."""
    internal_id = str(game_id or "").strip().casefold()
    if not re.fullmatch(r"[a-z0-9_.-]{2,80}", internal_id):
        raise ValueError("Select a valid game from the Vortex source scan before transferring.")
    info = metadata if isinstance(metadata, dict) else {}
    raw_domain = info.get("domainName")
    domain = normalize_game_domain(raw_domain) if raw_domain else _ID_TO_DOMAIN.get(internal_id, internal_id)
    if domain is None:
        raise ValueError(
            f"Vortex did not provide a usable Nexus domain for game '{internal_id}'. "
            "The transfer was stopped rather than guessing the target game."
        )
    display_name = next((
        str(info.get(key)).strip() for key in ("name", "gameName", "displayName")
        if isinstance(info.get(key), str) and str(info.get(key)).strip()
    ), None)
    if display_name is None:
        display_name = _DOMAIN_DISPLAY_NAMES.get(domain)
    return GameIdentity(
        domain=domain,
        vortex_id=internal_id,
        display_name=display_name,
    )
