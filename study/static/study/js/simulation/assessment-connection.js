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
})();
