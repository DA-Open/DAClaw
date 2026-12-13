import { useRef, useState, type FormEventHandler, type ReactNode } from "react";

export function ComposerForm({ children, onSubmit, onFiles, onDirectoryDrop }: {
  children: ReactNode;
  onSubmit: FormEventHandler<HTMLFormElement>;
  onFiles?: (files: File[]) => void;
  onDirectoryDrop?: () => void;
}) {
  const depth = useRef(0);
  const [dragging, setDragging] = useState(false);
  return <form className="dara-composer" data-file-drag={Boolean(onFiles && dragging)} onSubmit={onSubmit}
    onDragEnter={event => {
      if (!event.dataTransfer.types.includes("Files")) return;
      event.preventDefault();
      depth.current++;
      setDragging(true);
    }}
    onDragOver={event => {
      if (!event.dataTransfer.types.includes("Files")) return;
      event.preventDefault();
      event.dataTransfer.dropEffect = onFiles ? "copy" : "none";
    }}
    onDragLeave={() => {
      depth.current = Math.max(0, depth.current - 1);
      if (!depth.current) setDragging(false);
    }}
    onDrop={event => {
      if (!event.dataTransfer.types.includes("Files")) return;
      event.preventDefault();
      depth.current = 0;
      setDragging(false);
      if (!onFiles) return;
      const files = Array.from(event.dataTransfer.files);
      const directory = Array.from(event.dataTransfer.items)
        .some(item => item.kind === "file" && item.webkitGetAsEntry?.()?.isDirectory);
      if (directory || files.some(file => file.webkitRelativePath)) {
        onDirectoryDrop?.();
        return;
      }
      onFiles(files);
    }}>
    {children}
  </form>;
}
