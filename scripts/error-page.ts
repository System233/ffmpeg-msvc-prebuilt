import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { ErrorPage } from "../app/components/ErrorPage";
import { t, languageRegistry, languages, defaultLanguage } from "../app/i18n";
import { base, repo } from "./site-config";

// Render the same recovery UI as the React error boundary, without a router
// manifest or hydration payload. GitHub Pages serves it at arbitrary URLs.
export function errorPage(stylesheets: string[]) {
  const markup = languages
    .map((lang) =>
      renderToStaticMarkup(
        createElement(
          "div",
          { "data-error-language": lang, hidden: lang !== defaultLanguage },
          createElement(ErrorPage, {
            lang,
            base,
            repo,
          }),
        ),
      ),
    )
    .join("");
  const js = String.raw`(()=>{
    const base=__BASE__;
    function setTheme(theme){
      if(theme==="light"||theme==="dark")document.documentElement.dataset.theme=theme;
      else document.documentElement.removeAttribute("data-theme");
      document.querySelectorAll("[data-error-theme]").forEach(n=>n.value=theme);
    }
    function setLanguage(lang){
      if(!Object.hasOwn(__LOCALES__,lang))lang=__DEFAULT__;
      document.documentElement.lang=__LOCALES__[lang];
      document.title=__TITLES__[lang]+" | FFmpeg MSVC";
      document.querySelectorAll("[data-error-language]").forEach(n=>n.hidden=n.dataset.errorLanguage!==lang);
      document.querySelectorAll("[data-error-language-select]").forEach(n=>n.value=lang);
    }
    let theme="system";
    try{const stored=localStorage.getItem("theme");if(stored==="light"||stored==="dark")theme=stored}catch{}
    setTheme(theme);
    const path=location.pathname.startsWith(base)?location.pathname.slice(base.length):"";
    setLanguage(path.split("/")[0]);
    document.addEventListener("change",e=>{
      if(e.target.matches("[data-error-language-select]")){
        setLanguage(e.target.value);
        document.querySelector('[data-error-language="'+e.target.value+'"] [data-error-language-select]')?.focus();
        return;
      }
      if(!e.target.matches("[data-error-theme]"))return;
      const theme=e.target.value;
      setTheme(theme);
      try{localStorage.setItem("theme",theme)}catch{}
    });
  })()`
    .replace("__BASE__", JSON.stringify(base).replace(/</g, "\\u003c"))
    .replace("__DEFAULT__", JSON.stringify(defaultLanguage))
    .replaceAll(
      "__LOCALES__",
      JSON.stringify(
        Object.fromEntries(
          languages.map((code) => [code, languageRegistry[code].locale]),
        ),
      ),
    )
    .replace(
      "__TITLES__",
      JSON.stringify(
        Object.fromEntries(
          languages.map((code) => [code, t(code, "errorPage.pageNotFound")]),
        ),
      ).replace(/</g, "\\u003c"),
    );
  const links = stylesheets
    .map((href) =>
      renderToStaticMarkup(createElement("link", { rel: "stylesheet", href })),
    )
    .join("");
  return (
    '<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><meta name="robots" content="noindex"><title>' +
    t("en", "errorPage.pageNotFound") +
    " | FFmpeg MSVC</title>" +
    renderToStaticMarkup(
      createElement("link", { rel: "icon", href: base + "favicon.svg" }),
    ) +
    links +
    "<noscript><style>.error-theme{display:none}</style></noscript></head><body>" +
    markup +
    "<script>" +
    js +
    "</script></body></html>"
  );
}
