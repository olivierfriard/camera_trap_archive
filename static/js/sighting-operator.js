/* Camera operator defaults apply only after a new sighting's camera selection. */
(function () {
    "use strict";
    const operator = document.querySelector("[data-default-camera-operator]");
    const select = document.querySelector('select[name="camtrap_id"]');
    const details = document.getElementById("details");
    if (!operator || !select || !details) return;

    document.body.addEventListener("htmx:afterSwap", event => {
        if (event.detail.target !== details) return;
        const camera = details.querySelector("[data-camera-details]");
        if (!camera || camera.dataset.cameraId !== select.value) return;
        operator.value = [camera.dataset.cameraName, camera.dataset.cameraSurname]
            .map(value => (value || "").trim()).filter(Boolean).join(" ");
    });
})();
