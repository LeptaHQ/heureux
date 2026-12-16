(() => {
  "use strict";
  window.HeureuxWaitForConnection = (signal) => new Promise((resolve, reject) => {
    const finish = (settle, value) => {
      window.removeEventListener("online", connected);
      signal?.removeEventListener("abort", cancel);
      settle(value);
    };
    const connected = () => {
      if (navigator.onLine) finish(resolve);
    };
    const cancel = () => finish(reject, new DOMException("Aborted", "AbortError"));
    window.addEventListener("online", connected);
    signal?.addEventListener("abort", cancel);
    if (signal?.aborted) cancel();
    else connected();
  });

  // A lost acknowledgement doesn't mean the job wasn't queued. Return null so
  // the studio can check the saved attempt instead of repeating a paid POST.
  window.HeureuxSubmitAssessment = async (url, options, prompt) => {
    const controller = new AbortController();
    const abort = () => controller.abort();
    const request = {...options, signal: controller.signal};
    let timer;
    const start = () => { timer = setTimeout(abort, 15000); };
    const stop = () => { clearTimeout(timer); timer = null; };
    if (options.signal?.aborted) abort();
    options.signal?.addEventListener("abort", abort);
    try {
      // Don't time out the learner while the PIN dialog is open.
      if (!prompt) start();
      const response = await (prompt
        ? window.HeureuxAudioRequest(url, request, {...prompt, onPrompt: stop, onConfirm: start})
        : fetch(url, request));
      const json = response.headers.get("content-type")?.includes("application/json");
      if (!json && (response.ok || response.status >= 500)) return null;
      if (json) await response.clone().arrayBuffer();
      return response;
    } catch (error) {
      if (timer == null || options.signal?.aborted) throw error;
      return null;
    } finally {
      stop();
      options.signal?.removeEventListener("abort", abort);
    }
  };
})();
