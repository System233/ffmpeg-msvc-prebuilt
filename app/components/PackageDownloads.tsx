import { VariantNotice } from "./VariantNotice";
import { PackageNoteText } from "./PackageNoteText";
import { describeAssets } from "../domain/assets";
import { notices, type Variant } from "../domain/catalog";
import { type Language } from "../i18n";
import { AssetLink, AssetInspector } from "./ui";
import { assetLabel, packageNotes } from "../lib/asset-copy";
import { optionMeaning } from "../lib/option-copy";

type Props = {
  variant: Variant;
  linkage: string;
  lang: Language;
  label: string;
  date: string;
};

export function PackageDownloads({
  variant,
  linkage,
  lang,
  label,
  date,
}: Props) {
  const assets = describeAssets(variant, linkage);
  const note = packageNotes(assets, lang);
  return (
    <>
      <div className="package-downloads">
        {assets.map((d) => (
          <AssetLink
            key={d.kind}
            primary={d.kind === "binary"}
            secondary={d.kind !== "binary"}
            tooltip={optionMeaning(lang, d.kind)}
            asset={d.asset}
            lang={lang}
          >
            {assetLabel(d.kind, lang, true)}
          </AssetLink>
        ))}
        <AssetInspector
          variant={variant}
          linkage={linkage}
          lang={lang}
          label={label}
          date={date}
        />
      </div>
      <VariantNotice note={notices(variant.note)} lang={lang} />
      {note && (
        <p className="package-note muted">
          <PackageNoteText note={note} lang={lang} multiline />
        </p>
      )}
    </>
  );
}
