import { t, type Language } from "../i18n";

export function retentionLabel(lang: Language, expires?: string) {
  if (expires === undefined) return t(lang, "retention.permanent");
  return t(lang, "retention.expires", {
    date: expires.replace("T", " ").replace(/Z$/, ""),
  });
}

export function Retention({
  lang,
  expires,
}: {
  lang: Language;
  expires?: string;
}) {
  return (
    <p className="muted">
      {retentionLabel(lang, expires)}
      {expires !== undefined && (
        <>
          {" — "}
          {t(lang, "retention.detail")}
        </>
      )}
    </p>
  );
}
