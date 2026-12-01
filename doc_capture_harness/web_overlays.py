"""Helpers for hiding floating web-viewer UI with a javascript: URL typed into the address bar."""
from __future__ import annotations

import json


def hide_script(selectors: list[str], isolate=()) -> str:
    """A javascript: URL that keeps hiding elements matching ``selectors``, including inside shadow roots and iframes.

    If ``isolate`` selectors match somewhere, everything else is made invisible on a grey background."""
    s = json.dumps(",".join(selectors))
    # Apryse WebViewer: one page per view, fitted, so each screenshot is one whole page
    # Apryse grabs the arrow/PgDn keys and Ctrl+-, so page with our own capture-phase key listener and re-fit every tick
    fit = ("try{var W=window.WebViewer,i=W&&W.getInstance&&W.getInstance();if(i&&i.UI){if(!window.__plFit){window.__plFit=1;"
           "i.UI.setLayoutMode(i.UI.LayoutMode.Single);"
           "window.addEventListener('keydown',function(e){var d=i.Core.documentViewer,c=d.getCurrentPage(),n=d.getPageCount(),k=e.key,"
           "t=k=='PageDown'||k=='ArrowRight'?c+1:k=='PageUp'||k=='ArrowLeft'?c-1:k=='Home'?1:k=='End'?n:0;"
           "if(t){e.preventDefault();e.stopImmediatePropagation();d.setCurrentPage(Math.max(1,Math.min(n,t)),false)}},true)}"
           "if(i.UI.getFitMode()!==i.UI.FitMode.FitPage)i.UI.setFitMode(i.UI.FitMode.FitPage)}}catch(x){}")
    iso = ""
    if isolate:
        iso = ("var I=" + json.dumps(",".join(isolate)) + ";if(R.some(function(r){return r&&r.querySelector&&r.querySelector(I)}))R.forEach(function(r){"
               "if(!r||!r.querySelector||r.querySelector('#plIso'))return;var t=document.createElement('style');t.id='plIso';"
               "t.textContent=(r===document?'html,body{background:#808080!important}':'')+'*:not(iframe){visibility:hidden!important}iframe,'+I+','+I.split(',').join(' *,')+' *{visibility:visible!important}';"
               "(r.head||r).appendChild(t)});")
    return ("javascript:void(setInterval(function(){var S=" + s + ";var R=[];function h(r){R.push(r);r.querySelectorAll(S).forEach(function(e){e.style.setProperty('display','none','important')});"
            "r.querySelectorAll('*').forEach(function(e){if(e.shadowRoot)h(e.shadowRoot);if(e.localName=='iframe')try{h(e.contentDocument)}catch(x){}})}h(document);"
            + fit + iso + "},500))")
