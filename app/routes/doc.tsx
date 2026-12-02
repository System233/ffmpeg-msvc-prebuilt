import { documentPages, isDocumentPage } from "../content/config";
import { loadDocument } from "../content/markdown.server";
import { useLoaderData, useParams, Link } from "react-router";
import type {
  LoaderFunctionArgs,
  ShouldRevalidateFunctionArgs,
} from "react-router";
import { language, t } from "../i18n";
import { localized } from "../i18n/routing";
import { BookOpen, ListTree, X } from "lucide-react";
import { useEffect, useRef, useState, type MouseEvent } from "react";
export function loader({ request, params }: LoaderFunctionArgs) {
  const doc =
    new URL(request.url).pathname.split("/").filter(Boolean).at(-1) ?? "";
  if (!isDocumentPage(doc)) throw new Response("Not found", { status: 404 });
  const lang = language(params.lang);
  return { ...loadDocument(lang, doc), doc, lang };
}
export function shouldRevalidate({
  currentParams,
  nextParams,
  defaultShouldRevalidate,
}: ShouldRevalidateFunctionArgs) {
  return currentParams.lang !== nextParams.lang || defaultShouldRevalidate;
}
function docLinks(lang: ReturnType<typeof language>) {
  return documentPages.map(([path, key]) => [path, t(lang, key)] as const);
}
export const meta = ({
  data,
}: {
  data?: Awaited<ReturnType<typeof loader>>;
}) => [
  {
    title:
      ((data && docLinks(data.lang).find(([path]) => path === data.doc)?.[1]) ||
        t(data?.lang ?? "en", "seo.docsFallback")) + " | FFmpeg MSVC Prebuilt",
  },
];
export default function Doc() {
  const { html, toc, doc } = useLoaderData<typeof loader>(),
    lang = language(useParams().lang);
  const links = docLinks(lang);
  const navDialog = useRef<HTMLDialogElement>(null);
  const tocDialog = useRef<HTMLDialogElement>(null);
  const navTrigger = useRef<HTMLButtonElement>(null);
  const tocTrigger = useRef<HTMLButtonElement>(null);
  const [active, setActive] = useState(toc[0]?.id ?? "");

  useEffect(() => {
    navDialog.current?.close();
    tocDialog.current?.close();
  }, [doc, lang]);

  useEffect(() => {
    let frame = 0;
    const update = () => {
      frame = 0;
      const headings = Array.from(
        document.querySelectorAll<HTMLElement>(".prose h2[id], .prose h3[id]"),
      );
      let current = headings[0]?.id ?? "";
      for (const heading of headings) {
        if (heading.getBoundingClientRect().top > 142) break;
        current = heading.id;
      }
      setActive((previous) => (previous === current ? previous : current));
    };
    const schedule = () => {
      if (!frame) frame = requestAnimationFrame(update);
    };
    update();
    window.addEventListener("scroll", schedule, { passive: true });
    window.addEventListener("resize", schedule);
    window.addEventListener("hashchange", schedule);
    return () => {
      cancelAnimationFrame(frame);
      window.removeEventListener("scroll", schedule);
      window.removeEventListener("resize", schedule);
      window.removeEventListener("hashchange", schedule);
    };
  }, [doc, lang]);

  async function copyCode(e: MouseEvent<HTMLElement>) {
    const target = (e.target as HTMLElement).closest<HTMLButtonElement>(
      "[data-code-copy]",
    );
    if (!target || !e.currentTarget.contains(target)) return;
    const code = target.parentElement?.querySelector("pre code")?.textContent;
    if (!code) return;
    try {
      await navigator.clipboard.writeText(code);
      target.textContent = t(lang, "doc.copiedCode");
    } catch {
      target.textContent = t(lang, "doc.copyFailed");
    }
    window.setTimeout(() => {
      if (target.isConnected) target.textContent = t(lang, "doc.copyCode");
    }, 2000);
  }

  const closeOnBackdrop = (e: MouseEvent<HTMLDialogElement>) => {
    if (e.target === e.currentTarget) e.currentTarget.close();
  };
  const sections = (close?: () => void) =>
    toc.map((h) => (
      <a
        key={h.id}
        href={"#" + h.id}
        className={active === h.id ? "active" : undefined}
        aria-current={active === h.id ? "location" : undefined}
        style={{ paddingLeft: h.level === 3 ? 18 : 8 }}
        onClick={close}
      >
        {h.text}
      </a>
    ));
  const documents = (close?: () => void) =>
    links.map(([path, label]) => (
      <Link
        key={path}
        to={localized(lang, "/" + path + "/")}
        className={path === doc ? "active" : undefined}
        aria-current={path === doc ? "page" : undefined}
        onClick={close}
      >
        {label}
      </Link>
    ));
  return (
    <div className="doc-shell">
      <noscript>
        <style>{".doc-toolbar { display: none !important; }"}</style>
        <details className="doc-nojs-docs">
          <summary>{t(lang, "doc.openNav")}</summary>
          <nav className="doc-sheet-links" aria-label={t(lang, "doc.navLabel")}>
            {links.map(([path, label]) => (
              <a
                key={path}
                href={
                  import.meta.env.BASE_URL +
                  localized(lang, "/" + path + "/").slice(1)
                }
              >
                {label}
              </a>
            ))}
          </nav>
        </details>
        <details className="doc-nojs-toc">
          <summary>{t(lang, "doc.openToc")}</summary>
          <nav
            className="doc-sheet-links"
            aria-label={t(lang, "doc.onThisPage")}
          >
            {toc.map((h) => (
              <a key={h.id} href={"#" + h.id}>
                {h.text}
              </a>
            ))}
          </nav>
        </details>
      </noscript>
      <div className="doc-toolbar">
        <button
          ref={navTrigger}
          className="doc-open-nav"
          type="button"
          onClick={() => navDialog.current?.showModal()}
        >
          <BookOpen size={18} aria-hidden="true" />
          {t(lang, "doc.openNav")}
        </button>
        <button
          ref={tocTrigger}
          type="button"
          onClick={() => tocDialog.current?.showModal()}
        >
          <ListTree size={18} aria-hidden="true" />
          {t(lang, "doc.openToc")}
        </button>
      </div>
      <div className="doc-layout">
        <nav className="doc-nav" aria-label={t(lang, "doc.navLabel")}>
          <h2>{t(lang, "doc.title")}</h2>
          {documents()}
        </nav>
        <article
          className="prose"
          onClick={copyCode}
          dangerouslySetInnerHTML={{ __html: html }}
        />
        <nav className="doc-toc" aria-label={t(lang, "doc.onThisPage")}>
          <h2>{t(lang, "doc.onThisPage")}</h2>
          {sections()}
        </nav>
      </div>
      <dialog
        ref={navDialog}
        className="doc-sheet doc-sheet-nav"
        aria-label={t(lang, "doc.navLabel")}
        onClick={closeOnBackdrop}
        onClose={() => navTrigger.current?.focus({ preventScroll: true })}
      >
        <div className="doc-sheet-content">
          <div className="doc-sheet-head">
            <h2>{t(lang, "doc.title")}</h2>
            <button
              type="button"
              aria-label={t(lang, "doc.close")}
              onClick={() => navDialog.current?.close()}
            >
              <X size={20} aria-hidden="true" />
            </button>
          </div>
          <nav className="doc-sheet-links" aria-label={t(lang, "doc.navLabel")}>
            {documents(() => navDialog.current?.close())}
          </nav>
        </div>
      </dialog>
      <dialog
        ref={tocDialog}
        className="doc-sheet doc-sheet-toc"
        aria-label={t(lang, "doc.onThisPage")}
        onClick={closeOnBackdrop}
        onClose={() => tocTrigger.current?.focus({ preventScroll: true })}
      >
        <div className="doc-sheet-content">
          <div className="doc-sheet-head">
            <h2>{t(lang, "doc.onThisPage")}</h2>
            <button
              type="button"
              aria-label={t(lang, "doc.close")}
              onClick={() => tocDialog.current?.close()}
            >
              <X size={20} aria-hidden="true" />
            </button>
          </div>
          <nav
            className="doc-sheet-links"
            aria-label={t(lang, "doc.onThisPage")}
          >
            {sections(() => tocDialog.current?.close())}
          </nav>
        </div>
      </dialog>
    </div>
  );
}
