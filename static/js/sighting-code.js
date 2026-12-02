"use strict";

(() => {
    const form = document.getElementById("uploadForm");
    const date = document.getElementById("sightingDate");
    if (!form || !date || !form.hasAttribute("data-sighting-user-code")) return;
    const code = form.elements.namedItem("code");
    const automatic = form.elements.namedItem("auto_sighting_code");
    const camera = form.elements.namedItem("camtrap_id");
    const status = document.getElementById("sightingCodeStatus");
    if (!code || !automatic || !camera || !status) return;
    let requestNumber = 0;

    async function updateCode() {
        const currentRequest = ++requestNumber;
        automatic.value = "1";
        code.setCustomValidity("");
        status.textContent = "";
        const parts = /^(\d{4})-(\d{2})-(\d{2})$/.exec(date.value.trim());
        if (!parts) return;
        const year = Number(parts[1]);
        const month = Number(parts[2]);
        const day = Number(parts[3]);
        const calendar = new Date(0);
        calendar.setUTCFullYear(year, month - 1, day);
        if (year < 1 || calendar.getUTCFullYear() !== year ||
            calendar.getUTCMonth() !== month - 1 || calendar.getUTCDate() !== day) return;
        code.value = `A${parts[1].slice(-2)}${parts[2]}${parts[3]}${form.dataset.sightingUserCode}`;
        if (!camera.value) return;
        status.textContent = "Calcolo del codice avvistamento…";
        let errorMessage = "Impossibile calcolare il codice avvistamento. Riprova.";
        try {
            const query = new URLSearchParams({date: date.value.trim(), camtrap_id: camera.value});
            const response = await fetch(`${form.dataset.sightingCodeUrl}?${query}`, {cache: "no-store", redirect: "error"});
            const data = await response.json();
            if (currentRequest !== requestNumber) return;
            if (!response.ok) {
                errorMessage = data.error || errorMessage;
                throw new Error(errorMessage);
            }
            code.value = data.code;
            status.textContent = "Progressivo verificato al salvataggio.";
        } catch (error) {
            if (currentRequest !== requestNumber) return;
            status.textContent = errorMessage;
            code.setCustomValidity("Riprova il calcolo del codice oppure inseriscilo manualmente.");
        }
    }

    date.addEventListener("input", updateCode);
    date.addEventListener("change", updateCode);
    camera.addEventListener("change", updateCode);
    code.addEventListener("input", () => {
        ++requestNumber;
        automatic.value = "0";
        code.setCustomValidity("");
        status.textContent = "Codice personalizzato.";
    });
    if (automatic.value === "1") updateCode();
})();
