import hljs from "highlight.js/lib/core";
import powershell from "highlight.js/lib/languages/powershell";
import cmake from "highlight.js/lib/languages/cmake";
import c from "highlight.js/lib/languages/c";
import ini from "highlight.js/lib/languages/ini";
import json from "highlight.js/lib/languages/json";

hljs.registerLanguage("powershell", powershell);
hljs.registerLanguage("cmake", cmake);
hljs.registerLanguage("c", c);
hljs.registerLanguage("ini", ini);
hljs.registerLanguage("json", json);
hljs.registerLanguage("meson", (hljs) => ({
  name: "Meson",
  keywords: {
    keyword:
      "if elif else endif foreach endforeach break continue and or not in",
    literal: "true false",
    built_in:
      "project subproject dependency get_variable declare_dependency executable library shared_library static_library include_directories find_program import get_option meson set_variable message error warning configuration_data configure_file files",
  },
  contains: [hljs.HASH_COMMENT_MODE, hljs.APOS_STRING_MODE, hljs.C_NUMBER_MODE],
}));

export function HighlightedCode({
  code,
  language,
}: {
  code: string;
  language: string;
}) {
  if (!hljs.getLanguage(language)) return <code>{code}</code>;
  // highlight.js escapes source text before emitting its token spans.
  const html = hljs.highlight(code, { language, ignoreIllegals: true }).value;
  return (
    <code
      className={"hljs language-" + language}
      dangerouslySetInnerHTML={{ __html: html }}
    />
  );
}
