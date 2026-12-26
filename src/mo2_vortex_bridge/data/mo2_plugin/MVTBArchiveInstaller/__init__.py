"""MO2 plugin entry point for Mod Manager Toolkit's native archive queue."""
import mobase
from .plugin import MVTBArchiveInstaller, MVTBArchiveQueueRunner


def createPlugins() -> list[mobase.IPlugin]:
    return [MVTBArchiveInstaller(), MVTBArchiveQueueRunner()]
