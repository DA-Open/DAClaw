"""A registered split and the minimum source files required to run each task."""
from dataclasses import dataclass, field


@dataclass(frozen=True)
class TaskIndex:
    split: str
    ids: tuple[str, ...]
    total: int
    files: tuple[str, ...] = ()
    by_task: dict[str, tuple[str, ...]] = field(default_factory=dict)
    pins: dict[str, str] = field(default_factory=dict)
    reason: str = ""

    def inputs(self, selected):
        selected = tuple(selected)
        if not selected:
            return ()
        files = dict.fromkeys(self.files)
        for key in selected:
            files.update(dict.fromkeys(self.by_task.get(key, ())))
        return tuple(files)
