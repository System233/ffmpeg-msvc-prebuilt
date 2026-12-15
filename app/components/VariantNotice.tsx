import { CircleAlert } from "lucide-react";
import { Link } from "react-router";
import type { Notice } from "../domain/catalog";
import { localized } from "../i18n/routing";
import { t, type Language } from "../i18n";

const messages = {
  "legacy-lgpl-licensing": [
    "warning.legacyLgplDescription",
    "warning.legacyLgplAnchor",
  ],
  "ci-rebuild-20261128": [
    "warning.ciRebuildDescription",
    "warning.ciRebuildAnchor",
  ],
} as const;

function message(code: Notice) {
  return Object.hasOwn(messages, code)
    ? messages[code as keyof typeof messages]
    : undefined;
}

export function noticeText(note: readonly Notice[], lang: Language) {
  return note
    .map((code) => {
      const m = message(code);
      return m ? t(lang, m[0]) : code;
    })
    .join(" ");
}

export function NoticeContent({
  note,
  lang,
  onDetails,
}: {
  note: readonly Notice[];
  lang: Language;
  onDetails?: () => void;
}) {
  return (
    <>
      <CircleAlert className="notice-icon" size={16} aria-hidden="true" />
      <span>
        {note.map((code) => {
          const m = message(code);
          return (
            <span className="notice-message" key={code}>
              {m ? t(lang, m[0]) : code}
              {m && (
                <>
                  {" "}
                  <Link
                    to={localized(lang, "/history/") + t(lang, m[1])}
                    onClick={onDetails}
                  >
                    {t(lang, "variantNotice.viewDetails")} ↗
                  </Link>
                </>
              )}
            </span>
          );
        })}
      </span>
    </>
  );
}

export function VariantNotice({
  note,
  lang,
}: {
  note?: readonly Notice[];
  lang: Language;
}) {
  if (!note?.length) return null;
  return (
    <p className="variant-notice">
      <NoticeContent note={note} lang={lang} />
    </p>
  );
}
