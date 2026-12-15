"use client";

import { ArrowRight, CircleCheck, Clock3, LoaderCircle, X } from "lucide-react";
import { useEffect, useId, useRef, type ButtonHTMLAttributes, type ReactNode } from "react";
import { phaseLabels, type Phase } from "../demo";

export function Button({ kind = "secondary", className = "", ...props }: ButtonHTMLAttributes<HTMLButtonElement> & {
  kind?: "primary" | "secondary" | "quiet" | "danger";
}) {
  return <button {...props} type={props.type ?? "button"} className={`button ${kind} ${className}`} />;
}

export function Badge({ children, tone = "neutral" }: { children: ReactNode; tone?: "neutral" | "green" | "blue" | "amber" }) {
  return <span className={`badge ${tone}`}>{children}</span>;
}

export function Status({ phase }: { phase: Phase }) {
  return <Badge tone={phase === "accepted" ? "green" : phase === "queued" ? "neutral" : "blue"}>
    {phase === "accepted" ? <CircleCheck size={13} /> : phase === "queued" ? <Clock3 size={13} /> : <LoaderCircle size={13} className="spin" />}
    {phaseLabels[phase]}
  </Badge>;
}

export function PageHeading({ title, detail, children }: { title: string; detail?: string; children?: ReactNode }) {
  return <header className="page-heading"><div><h1>{title}</h1>{detail && <p>{detail}</p>}</div>{children}</header>;
}

export function LinkButton({ href, children }: { href: string; children: ReactNode }) {
  return <a className="text-link" href={href}>{children}<ArrowRight size={15} /></a>;
}

export function Modal({ title, detail, children, onClose, drawer = false }: {
  title: string; detail?: string; children: ReactNode; onClose: () => void; drawer?: boolean;
}) {
  const dialog = useRef<HTMLDialogElement>(null);
  const heading = useId();
  useEffect(() => {
    const node = dialog.current;
    node?.showModal();
    return () => node?.close();
  }, []);
  return <dialog ref={dialog} className={drawer ? "dialog drawer" : "dialog"} aria-labelledby={heading}
    onCancel={event => { event.preventDefault(); onClose(); }}
    onClick={event => { if (event.target === event.currentTarget) onClose(); }}>
    <div className="dialog-inner">
      <header className="dialog-header"><div><h2 id={heading}>{title}</h2>{detail && <p>{detail}</p>}</div>
        <button className="icon-button" type="button" onClick={onClose} aria-label="关闭"><X size={20} /></button>
      </header>
      {children}
    </div>
  </dialog>;
}
