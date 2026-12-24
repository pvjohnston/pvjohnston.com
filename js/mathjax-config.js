(function () {
  'use strict';

  var pending;
  var config = {
    tex: {
        // Pandoc emits real math as \(…\) / \[…\], never bare $…$ — so the
        // dollar delimiters add nothing but cause currency ("$300K … $559K")
        // to be paired into math at render time. Use only the brace forms.
        inlineMath: [['\\(', '\\)']],
        displayMath: [['\\[', '\\]']],
        processEscapes: true,
        packages: {'[+]': ['base', 'ams', 'noerrors', 'noundefined', '[tex]/mhchem']},
        tags: 'ams'
    },
    options: {
        ignoreHtmlClass: 'tex2jax_ignore',
        processHtmlClass: 'tex2jax_process'
    },
    loader: {
        load: ['[tex]/mhchem']
    }
  };

  function loadMathJax() {
    window.MathJax = config;
    var script = document.createElement('script');
    script.id = 'MathJax-script';
    script.src = 'https://cdn.jsdelivr.net/npm/mathjax@3.2.2/es5/tex-mml-chtml.js';
    script.integrity = 'sha384-Wuix6BuhrWbjDBs24bXrjf4ZQ5aFeFWBuKkFekO2t8xFU0iNaLQfp2K6/1Nxveei';
    script.crossOrigin = 'anonymous';
    script.async = true;
    pending = new Promise(function (resolve) {
      script.onload = function () {
        var startup = window.MathJax.startup;
        resolve(startup && startup.promise);
      };
      script.onerror = function () { resolve(); };
      document.head.appendChild(script);
    }).catch(function () {});
  }

  // The reel can add math after the initial page scan. Queue rapid slide
  // changes behind startup and skip any figure that has since been replaced.
  window.typesetFeaturedMath = function (el) {
    if (!el.querySelector('.math') && !/\\[(\[]/.test(el.textContent)) return;
    if (!pending) loadMathJax();
    pending = pending.then(function () {
      // Startup may already have typeset the slide during its document scan.
      if (el.isConnected && !el.querySelector('mjx-container') && window.MathJax.typesetPromise) {
        return window.MathJax.typesetPromise([el]);
      }
    }).catch(function () {});
  };

  if (document.querySelector('.math')) loadMathJax();
})();
