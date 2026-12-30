(function () {
    "use strict";

    const POSES = [
        "Step 1 of 7: Front-facing view (look straight at the camera)",
        "Step 2 of 7: Slightly turned left",
        "Step 3 of 7: Slightly turned right",
        "Step 4 of 7: Slightly looking upward",
        "Step 5 of 7: Slightly looking downward",
        "Step 6 of 7: Head turned further left (optional bonus angle)",
        "Step 7 of 7: Head turned further right (optional bonus angle)"
    ];
    const MIN_REQUIRED_PHOTOS = 5;

    const form = document.getElementById("enrollForm");
    if (!form) return;

    const token = form.getAttribute("data-token") || "";
    const csrfMeta = document.querySelector('meta[name="csrf-token"]');
    const csrfToken = csrfMeta ? csrfMeta.getAttribute("content") : "";

    const alertBox = document.getElementById("enrollAlertBox");
    const nameInput = document.getElementById("enrollName");
    const rollInput = document.getElementById("enrollRoll");
    const classInput = document.getElementById("enrollClass");
    const divInput = document.getElementById("enrollDiv");
    const consentInput = document.getElementById("enrollConsent");
    const enableCameraBtn = document.getElementById("enableCameraBtn");
    const capturePoseBtn = document.getElementById("capturePoseBtn");
    const mobileCameraBtn = document.getElementById("mobileCameraBtn");
    const mobileCameraInput = document.getElementById("mobileCameraInput");
    const galleryUploadBtn = document.getElementById("galleryUploadBtn");
    const galleryUploadInput = document.getElementById("galleryUploadInput");
    const retakeLastBtn = document.getElementById("retakeLastBtn");
    const resetPosesBtn = document.getElementById("resetPosesBtn");
    const submitEnrollBtn = document.getElementById("submitEnrollBtn");
    const videoEl = document.getElementById("enrollVideo");
    const canvasEl = document.getElementById("enrollCanvas");
    const poseInstruction = document.getElementById("poseInstruction");
    const poseProgressText = document.getElementById("poseProgressText");
    const poseProgressBar = document.getElementById("poseProgressBar");
    const poseThumbs = document.getElementById("poseThumbs");
    const successCard = document.getElementById("enrollSuccessCard");
    const successTitle = document.getElementById("enrollSuccessTitle");
    const successMessage = document.getElementById("enrollSuccessMessage");

    let stream = null;
    let capturedBlobs = [];
    let thumbUrls = [];
    let busy = false;

    function showAlert(kind, msg) {
        if (!alertBox) return;
        alertBox.className = "alert alert-" + (kind || "info");
        alertBox.textContent = msg;
        alertBox.hidden = false;
    }

    function hideAlert() {
        if (alertBox) alertBox.hidden = true;
    }

    function updateProgressUI() {
        const count = capturedBlobs.length;
        const total = POSES.length;
        if (poseProgressText) {
            poseProgressText.textContent = count + " / " + total + " angles captured (minimum " + MIN_REQUIRED_PHOTOS + " required)";
        }
        if (poseProgressBar) {
            poseProgressBar.style.width = String(Math.round((count / total) * 100)) + "%";
        }
        if (poseInstruction) {
            if (count >= total) {
                poseInstruction.textContent = "All 7 angles captured! Review your details and submit registration.";
            } else if (count >= MIN_REQUIRED_PHOTOS) {
                poseInstruction.textContent = POSES[count] + " — or submit now (" + count + " ready).";
            } else {
                poseInstruction.textContent = POSES[count];
            }
        }
        if (capturePoseBtn) {
            capturePoseBtn.disabled = !stream || count >= total || busy || !consentInput.checked;
        }
        if (mobileCameraBtn) {
            mobileCameraBtn.disabled = count >= total || busy || !consentInput.checked;
        }
        if (galleryUploadBtn) {
            galleryUploadBtn.disabled = count >= total || busy || !consentInput.checked;
        }
        if (retakeLastBtn) {
            retakeLastBtn.disabled = count === 0 || busy;
        }
        if (resetPosesBtn) {
            resetPosesBtn.disabled = count === 0 || busy;
        }
        if (submitEnrollBtn) {
            submitEnrollBtn.disabled = count < MIN_REQUIRED_PHOTOS || !consentInput.checked || busy;
        }
    }

    function renderThumbnails() {
        if (!poseThumbs) return;
        thumbUrls.forEach(function (u) {
            URL.revokeObjectURL(u);
        });
        thumbUrls = [];
        poseThumbs.replaceChildren();
        capturedBlobs.forEach(function (blob, idx) {
            const item = document.createElement("div");
            item.className = "pose-thumb-item";
            const removeBtn = document.createElement("button");
            removeBtn.type = "button";
            removeBtn.className = "pose-thumb-remove";
            removeBtn.setAttribute("aria-label", "Remove photo " + String(idx + 1));
            removeBtn.textContent = "×";
            removeBtn.addEventListener("click", function () {
                if (busy) return;
                capturedBlobs.splice(idx, 1);
                renderThumbnails();
                updateProgressUI();
            });
            const img = document.createElement("img");
            const objUrl = URL.createObjectURL(blob);
            thumbUrls.push(objUrl);
            img.src = objUrl;
            img.alt = "Angle " + String(idx + 1);
            const cap = document.createElement("span");
            cap.textContent = "#" + String(idx + 1);
            item.appendChild(removeBtn);
            item.appendChild(img);
            item.appendChild(cap);
            poseThumbs.appendChild(item);
        });
    }

    function stopCamera() {
        if (stream) {
            stream.getTracks().forEach(function (t) {
                t.stop();
            });
            stream = null;
        }
        if (videoEl) {
            videoEl.srcObject = null;
        }
        if (enableCameraBtn) {
            enableCameraBtn.textContent = "Enable Camera";
            enableCameraBtn.disabled = false;
        }
    }

    if (consentInput) {
        consentInput.addEventListener("change", updateProgressUI);
    }

    function activateMobileCameraFallback(noticeMessage) {
        if (mobileCameraBtn) {
            mobileCameraBtn.hidden = false;
        }
        if (noticeMessage) {
            showAlert("warning", noticeMessage);
        }
        updateProgressUI();
    }

    const liveCameraSupported = Boolean(
        navigator.mediaDevices && navigator.mediaDevices.getUserMedia
    );
    if (!liveCameraSupported) {
        activateMobileCameraFallback(
            window.isSecureContext === false
                ? "Live camera preview requires HTTPS on mobile browsers. Use 'Use Phone Camera' or 'Upload from Gallery' below."
                : "Live camera preview is unavailable in this browser. Use 'Use Phone Camera' or 'Upload from Gallery' below."
        );
    }

    if (enableCameraBtn) {
        enableCameraBtn.addEventListener("click", async function () {
            hideAlert();
            if (!consentInput || !consentInput.checked) {
                showAlert("warning", "Please read and accept the biometric privacy consent notice before enabling the camera.");
                return;
            }
            if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
                activateMobileCameraFallback(
                    window.isSecureContext === false
                        ? "Live camera preview requires HTTPS on mobile browsers. Use 'Take Pose Photo (Phone Camera)' below."
                        : "Live camera preview is not supported in this browser. Use 'Take Pose Photo (Phone Camera)' below."
                );
                return;
            }
            try {
                stream = await navigator.mediaDevices.getUserMedia({
                    video: { facingMode: "user", width: { ideal: 640 }, height: { ideal: 480 } },
                    audio: false
                });
                videoEl.srcObject = stream;
                enableCameraBtn.textContent = "Camera Active";
                enableCameraBtn.disabled = true;
                updateProgressUI();
            } catch (err) {
                const errName = err && err.name ? err.name : "";
                if (errName === "NotAllowedError" || errName === "PermissionDeniedError") {
                    showAlert("error", "Camera permission was denied. Please allow camera access in your browser and try again.");
                } else if (errName === "NotFoundError" || errName === "DevicesNotFoundError") {
                    showAlert("error", "No camera device was found on this device.");
                } else if (errName === "NotReadableError" || errName === "TrackStartError") {
                    showAlert("error", "Camera is currently in use by another application.");
                } else {
                    activateMobileCameraFallback("Unable to start live preview. You can use 'Take Pose Photo (Phone Camera)' below.");
                }
            }
        });
    }

    async function validateAndStorePoseBlob(blob) {
        const fd = new FormData();
        fd.append("frame", blob, "pose.jpg");
        const resp = await fetch("/enroll/" + encodeURIComponent(token) + "/validate-frame", {
            method: "POST",
            headers: { "X-CSRFToken": csrfToken },
            body: fd
        });
        const data = await resp.json();
        if (!resp.ok || !data.ok) {
            showAlert("warning", data.error || "Face quality check failed. Please retake this angle.");
            return false;
        }
        capturedBlobs.push(blob);
        renderThumbnails();
        return true;
    }

    async function normalizeAndValidateImageFile(file) {
        const allowedMime = ["image/jpeg", "image/png", "image/webp"];
        if (file.type && !allowedMime.includes(file.type.toLowerCase())) {
            showAlert("error", "Unsupported file type '" + file.type + "'. Please select a JPEG, PNG, or WEBP photo.");
            return false;
        }
        if (file.size > 10 * 1024 * 1024) {
            showAlert("error", "Selected photo is too large. Please pick a smaller image.");
            return false;
        }
        const imgUrl = URL.createObjectURL(file);
        try {
            const img = await new Promise(function (resolve, reject) {
                const el = new Image();
                el.onload = function () { resolve(el); };
                el.onerror = function () { reject(new Error("Invalid image")); };
                el.src = imgUrl;
            });

            const maxDim = 720;
            let w = img.naturalWidth || 640;
            let h = img.naturalHeight || 480;
            if (w > maxDim || h > maxDim) {
                const scale = maxDim / Math.max(w, h);
                w = Math.max(1, Math.round(w * scale));
                h = Math.max(1, Math.round(h * scale));
            }
            canvasEl.width = w;
            canvasEl.height = h;
            const ctx = canvasEl.getContext("2d");
            ctx.drawImage(img, 0, 0, w, h);

            const blob = await new Promise(function (resolve) {
                canvasEl.toBlob(resolve, "image/jpeg", 0.90);
            });
            if (!blob) {
                throw new Error("Could not process photo.");
            }
            return await validateAndStorePoseBlob(blob);
        } finally {
            URL.revokeObjectURL(imgUrl);
        }
    }

    if (mobileCameraBtn && mobileCameraInput) {
        mobileCameraBtn.addEventListener("click", function () {
            if (busy || capturedBlobs.length >= POSES.length) return;
            if (!consentInput || !consentInput.checked) {
                showAlert("warning", "Consent is required before capturing facial photos.");
                return;
            }
            mobileCameraInput.value = "";
            mobileCameraInput.click();
        });

        mobileCameraInput.addEventListener("change", async function () {
            const file = mobileCameraInput.files && mobileCameraInput.files[0];
            if (!file || busy || capturedBlobs.length >= POSES.length) return;
            hideAlert();
            busy = true;
            mobileCameraBtn.textContent = "Checking photo...";
            updateProgressUI();

            try {
                await normalizeAndValidateImageFile(file);
            } catch (err) {
                showAlert("error", "Unable to read or validate the captured photo. Please try again.");
            } finally {
                busy = false;
                mobileCameraBtn.textContent = "Use Phone Camera";
                updateProgressUI();
            }
        });
    }

    if (galleryUploadBtn && galleryUploadInput) {
        galleryUploadBtn.addEventListener("click", function () {
            if (busy || capturedBlobs.length >= POSES.length) return;
            if (!consentInput || !consentInput.checked) {
                showAlert("warning", "Consent is required before uploading facial photos.");
                return;
            }
            galleryUploadInput.value = "";
            galleryUploadInput.click();
        });

        galleryUploadInput.addEventListener("change", async function () {
            const files = Array.from(galleryUploadInput.files || []);
            if (files.length === 0 || busy || capturedBlobs.length >= POSES.length) return;
            hideAlert();
            busy = true;
            updateProgressUI();

            let acceptedCount = 0;
            let lastRejectMsg = "";
            try {
                for (let i = 0; i < files.length && capturedBlobs.length < POSES.length; i++) {
                    galleryUploadBtn.textContent = "Checking " + String(i + 1) + "/" + String(files.length) + "...";
                    try {
                        const ok = await normalizeAndValidateImageFile(files[i]);
                        if (ok) {
                            acceptedCount += 1;
                        } else if (alertBox && !alertBox.hidden) {
                            lastRejectMsg = alertBox.textContent;
                        }
                    } catch (err) {
                        lastRejectMsg = "One selected file could not be decoded as a valid image.";
                    }
                }
                if (acceptedCount > 0 && lastRejectMsg) {
                    showAlert("warning", acceptedCount + " photo(s) accepted. Some photos were skipped: " + lastRejectMsg);
                } else if (acceptedCount > 0 && !lastRejectMsg) {
                    hideAlert();
                } else if (lastRejectMsg) {
                    showAlert("error", lastRejectMsg);
                }
            } finally {
                busy = false;
                galleryUploadBtn.textContent = "Upload from Gallery";
                updateProgressUI();
            }
        });
    }

    if (capturePoseBtn) {
        capturePoseBtn.addEventListener("click", async function () {
            if (!stream || busy || capturedBlobs.length >= POSES.length) return;
            if (!consentInput || !consentInput.checked) {
                showAlert("warning", "Consent is required before capturing facial photos.");
                return;
            }
            if (!videoEl || videoEl.readyState < 2 || !videoEl.videoWidth) {
                showAlert("warning", "Camera preview is still warming up. Please wait a second and retry.");
                return;
            }
            hideAlert();
            busy = true;
            capturePoseBtn.textContent = "Checking face...";
            updateProgressUI();

            try {
                const vw = videoEl.videoWidth || 640;
                const vh = videoEl.videoHeight || 480;
                canvasEl.width = vw;
                canvasEl.height = vh;
                const ctx = canvasEl.getContext("2d");
                ctx.drawImage(videoEl, 0, 0, vw, vh);

                const blob = await new Promise(function (resolve) {
                    canvasEl.toBlob(resolve, "image/jpeg", 0.92);
                });
                if (!blob) {
                    throw new Error("Could not capture frame.");
                }

                await validateAndStorePoseBlob(blob);
            } catch (err) {
                showAlert("error", "Unable to validate face frame. Please check your connection and try again.");
            } finally {
                busy = false;
                capturePoseBtn.textContent = "Capture Current Angle";
                updateProgressUI();
            }
        });
    }

    if (retakeLastBtn) {
        retakeLastBtn.addEventListener("click", function () {
            if (busy || capturedBlobs.length === 0) return;
            capturedBlobs.pop();
            renderThumbnails();
            hideAlert();
            updateProgressUI();
        });
    }

    if (resetPosesBtn) {
        resetPosesBtn.addEventListener("click", function () {
            capturedBlobs = [];
            renderThumbnails();
            hideAlert();
            updateProgressUI();
        });
    }

    form.addEventListener("submit", async function (event) {
        event.preventDefault();
        if (busy) return;
        const fullName = (nameInput ? nameInput.value : "").trim();
        const rollVal = (rollInput ? rollInput.value : "").trim();
        const classVal = (classInput ? classInput.value : "").trim();
        const divVal = (divInput ? divInput.value : "").trim();

        if (!fullName || !rollVal || !classVal || !divVal) {
            showAlert("warning", "Please enter your full name, roll number, class, and division.");
            return;
        }
        if (!/^[A-Za-z0-9 ._-]+$/.test(fullName)) {
            showAlert("warning", "Full name may only contain letters, numbers, spaces, periods, hyphens, and underscores.");
            return;
        }
        if (!consentInput || !consentInput.checked) {
            showAlert("warning", "Please accept the biometric consent notice.");
            return;
        }
        if (capturedBlobs.length < MIN_REQUIRED_PHOTOS) {
            showAlert("warning", "Please capture or upload at least " + MIN_REQUIRED_PHOTOS + " clear face angles before submitting.");
            return;
        }

        hideAlert();
        busy = true;
        submitEnrollBtn.textContent = "Processing templates...";
        updateProgressUI();

        try {
            const fd = new FormData(form);
            fd.set("consent_given", "1");
            capturedBlobs.forEach(function (blob, idx) {
                fd.append("photos", blob, "pose_" + String(idx + 1) + ".jpg");
            });

            const resp = await fetch("/enroll/" + encodeURIComponent(token) + "/submit", {
                method: "POST",
                headers: { "X-CSRFToken": csrfToken },
                body: fd
            });
            const data = await resp.json();
            if (!resp.ok || !data.ok) {
                showAlert("error", data.error || "Registration failed. Please check your details.");
                return;
            }

            stopCamera();
            capturedBlobs = [];
            renderThumbnails();
            form.hidden = true;
            if (successCard) {
                successTitle.textContent = data.registration_status === "Enrolled"
                    ? "Registration Complete"
                    : "Registration Saved (Pending Template Retry)";
                successMessage.textContent = data.message || "Your registration has been recorded.";
                successCard.hidden = false;
            }
        } catch (err) {
            showAlert("error", "Network error submitting registration.");
        } finally {
            busy = false;
            submitEnrollBtn.textContent = "Submit Registration";
            updateProgressUI();
        }
    });

    window.addEventListener("beforeunload", stopCamera);
    window.addEventListener("pagehide", stopCamera);
    updateProgressUI();
})();
