(function () {
    "use strict";

    // Mobile sidebar drawer toggle
    const sidebar = document.getElementById("sidebar");
    const backdrop = document.getElementById("sidebarBackdrop");
    const menuToggle = document.getElementById("menuToggle");

    function setSidebarOpen(isOpen) {
        if (!sidebar || !backdrop) return;
        sidebar.classList.toggle("open", isOpen);
        backdrop.classList.toggle("open", isOpen);
        if (menuToggle) {
            menuToggle.setAttribute("aria-expanded", String(isOpen));
        }
    }

    if (menuToggle) {
        menuToggle.addEventListener("click", function () {
            const isOpen = sidebar && sidebar.classList.contains("open");
            setSidebarOpen(!isOpen);
        });
    }

    if (backdrop) {
        backdrop.addEventListener("click", function () {
            setSidebarOpen(false);
        });
    }

    function showToast(message) {
        const toast = document.getElementById("toast");
        if (!toast) return;
        toast.textContent = message;
        toast.classList.add("show");
        window.clearTimeout(showToast._timer);
        showToast._timer = window.setTimeout(function () {
            toast.classList.remove("show");
        }, 2500);
    }

    function getCsrfToken() {
        const meta = document.querySelector('meta[name="csrf-token"]');
        return meta ? meta.getAttribute("content") : "";
    }

    function formatTime12h(value) {
        if (value === null || value === undefined) return "";
        const text = String(value).trim();
        if (!text || text === "—" || text === "--" || text === "-") return text;
        if (/\b(AM|PM)$/i.test(text)) return text;
        if (/^\d{4}-\d{2}-\d{2}\s+\d{1,2}:\d{2}/.test(text)) {
            return formatDateTime12h(text);
        }
        const m = /^(\d{1,2}):(\d{2})(?::(\d{2}))?$/.exec(text);
        if (!m) return text;
        const h24 = Number(m[1]);
        const min = Number(m[2]);
        const sec = m[3] !== undefined ? Number(m[3]) : null;
        if (h24 < 0 || h24 > 23 || min < 0 || min > 59 || (sec !== null && (sec < 0 || sec > 59))) {
            return text;
        }
        const period = h24 >= 12 ? "PM" : "AM";
        const h12 = h24 % 12 === 0 ? 12 : (h24 % 12);
        const hh = String(h12).padStart(2, "0");
        const mm = String(min).padStart(2, "0");
        if (sec !== null) {
            return hh + ":" + mm + ":" + String(sec).padStart(2, "0") + " " + period;
        }
        return hh + ":" + mm + " " + period;
    }

    function formatDateTime12h(value) {
        if (value === null || value === undefined) return "";
        const text = String(value).trim();
        if (!text || text === "—" || text === "--" || text === "-") return text;
        const parts = text.split(/\s+/);
        if (parts.length >= 2 && /^\d{4}-\d{2}-\d{2}$/.test(parts[0])) {
            if (parts.slice(2).some(function (p) { return /^(AM|PM)$/i.test(p); })) {
                return text;
            }
            const t12 = formatTime12h(parts[1]);
            const rest = parts.length > 2 ? " " + parts.slice(2).join(" ") : "";
            return parts[0] + " " + t12 + rest;
        }
        return formatTime12h(text);
    }

    function syncTimeInputHint(inputEl) {
        if (!inputEl) return;
        const next = inputEl.nextElementSibling;
        if (!next || !next.classList.contains("time-12h-hint")) return;
        const formatted = formatTime12h(inputEl.value);
        next.textContent = formatted || "—";
    }

    function attachTimeInput12hHint(inputEl) {
        if (!inputEl || inputEl.dataset.timeHintAttached === "1") {
            syncTimeInputHint(inputEl);
            return;
        }
        inputEl.dataset.timeHintAttached = "1";
        const hint = document.createElement("span");
        hint.className = "time-12h-hint mono";
        hint.setAttribute("aria-hidden", "true");
        inputEl.insertAdjacentElement("afterend", hint);
        syncTimeInputHint(inputEl);
        inputEl.addEventListener("input", function () { syncTimeInputHint(inputEl); });
        inputEl.addEventListener("change", function () { syncTimeInputHint(inputEl); });
    }

    document.querySelectorAll('input[type="time"]').forEach(attachTimeInput12hHint);

    // Dashboard table filtering, recognition controls, and refresh
    const dashboardRoot = document.getElementById("dashboardRoot");
    if (dashboardRoot) {
        const lectureSelect = document.getElementById("lectureSelect");
        const dashboardDateSelect = document.getElementById("dashboardDateSelect");
        const searchInput = document.getElementById("dashboardSearch");
        const statusSelect = document.getElementById("dashboardStatusFilter");
        const refreshBtn = document.getElementById("dashboardRefreshBtn");
        const tableBody = document.getElementById("dashboardTableBody");
        const recordCountLabel = document.getElementById("dashboardRecordCount");

        const startBtn = document.getElementById("startRecognitionBtn");
        const stopBtn = document.getElementById("stopRecognitionBtn");
        const autoSchedulerBtn = document.getElementById("autoSchedulerToggleBtn");
        const dashGenerateSlotsBtn = document.getElementById("dashGenerateSlotsBtn");
        const recoverLectureBtn = document.getElementById("recoverLectureBtn");
        const recStatusBadge = document.getElementById("recognitionStatusBadge");
        const camHealthBadge = document.getElementById("cameraHealthBadge");
        const camHealthMeta = document.getElementById("cameraHealthMeta");
        const recStatusMsg = document.getElementById("recognitionStatusMessage");
        const liveCameraImage = document.getElementById("liveCameraImage");
        const liveCameraPlaceholder = document.getElementById("liveCameraPlaceholder");
        const liveCameraMessage = document.getElementById("liveCameraMessage");

        let pollTimer = null;
        let idlePollTimer = null;
        let activeModalType = null;
        let currentRecords = [];
        try {
            const initialJson = dashboardRoot.getAttribute("data-records");
            currentRecords = initialJson ? JSON.parse(initialJson) : [];
        } catch (err) {
            currentRecords = [];
        }

        let currentRoster = [];
        try {
            const rosterJson = dashboardRoot.getAttribute("data-roster");
            currentRoster = rosterJson ? JSON.parse(rosterJson) : [];
        } catch (err) {
            currentRoster = [];
        }

        let currentReviews = [];
        try {
            const reviewsJson = dashboardRoot.getAttribute("data-reviews");
            currentReviews = reviewsJson ? JSON.parse(reviewsJson) : [];
        } catch (err) {
            currentReviews = [];
        }

        let currentUnknownCaptures = [];
        try {
            const unkJson = dashboardRoot.getAttribute("data-unknown-captures");
            currentUnknownCaptures = unkJson ? JSON.parse(unkJson) : [];
        } catch (err) {
            currentUnknownCaptures = [];
        }

        let allTeacherStudents = [];
        try {
            const stuJson = dashboardRoot.getAttribute("data-all-students");
            allTeacherStudents = stuJson ? JSON.parse(stuJson) : [];
        } catch (err) {
            allTeacherStudents = [];
        }

        let initialRec = {};
        try {
            const recJson = dashboardRoot.getAttribute("data-recognition");
            initialRec = recJson ? JSON.parse(recJson) : {};
        } catch (err) {
            initialRec = {};
        }
        let currentRecognition = initialRec;
        let currentSummary = {};

        function badgeClassForStatus(status) {
            switch (status) {
                case "Present":
                    return "badge badge-present";
                case "Late":
                    return "badge badge-late";
                case "Approved":
                    return "badge badge-approved";
                case "Absent":
                    return "badge badge-absent";
                case "Pending":
                    return "badge badge-neutral";
                case "Needs Review":
                    return "badge badge-review";
                default:
                    return "badge badge-neutral";
            }
        }

        function displayStatusText(status) {
            if (status === "Needs Review") {
                return "Review Required";
            }
            return status || "Recorded";
        }

        function renderDashboardRows() {
            if (!tableBody) return;
            const query = (searchInput ? searchInput.value : "").trim().toLowerCase();
            const statusFilter = statusSelect ? statusSelect.value : "";

            const filtered = currentRecords.filter(function (row) {
                const nameMatch = (row.student_name || "").toLowerCase().includes(query);
                const rollMatch = (row.roll_number || "").toLowerCase().includes(query);
                const matchesQuery = !query || nameMatch || rollMatch;
                const matchesStatus = !statusFilter || row.status === statusFilter;
                return matchesQuery && matchesStatus;
            });

            tableBody.replaceChildren();

            if (recordCountLabel) {
                recordCountLabel.textContent = filtered.length
                    ? filtered.length + " student record(s)"
                    : "No matching records";
            }

            if (filtered.length === 0) {
                const tr = document.createElement("tr");
                const td = document.createElement("td");
                td.colSpan = 6;
                td.className = "muted";
                td.style.textAlign = "center";
                td.style.padding = "24px 16px";
                td.textContent = currentRecords.length
                    ? "No students match your current search or filter."
                    : "No attendance records available for this lecture yet.";
                tr.appendChild(td);
                tableBody.appendChild(tr);
                return;
            }

            filtered.forEach(function (row) {
                const tr = document.createElement("tr");

                const nameCell = document.createElement("td");
                const nameStrong = document.createElement("strong");
                nameStrong.textContent = row.student_name || "Unknown";
                nameCell.appendChild(nameStrong);
                tr.appendChild(nameCell);

                const rollCell = document.createElement("td");
                rollCell.className = row.roll_number ? "mono" : "muted";
                rollCell.textContent = row.roll_number || "—";
                tr.appendChild(rollCell);

                const statusCell = document.createElement("td");
                const badge = document.createElement("span");
                badge.className = badgeClassForStatus(row.status);
                badge.textContent = displayStatusText(row.status);
                statusCell.appendChild(badge);
                tr.appendChild(statusCell);

                const entryCell = document.createElement("td");
                entryCell.className = row.entry_time ? "mono" : "muted";
                entryCell.textContent = row.entry_time ? formatTime12h(row.entry_time) : "—";
                tr.appendChild(entryCell);

                const lastSeenCell = document.createElement("td");
                lastSeenCell.className = row.last_seen_time ? "mono" : "muted";
                lastSeenCell.textContent = row.last_seen_time ? formatTime12h(row.last_seen_time) : "—";
                tr.appendChild(lastSeenCell);

                const actionCell = document.createElement("td");
                const corBtn = document.createElement("button");
                corBtn.type = "button";
                corBtn.className = "btn btn-secondary btn-sm";
                corBtn.textContent = "Correct";
                corBtn.addEventListener("click", function () {
                    openManualCorrectModal(row.student_name);
                });
                actionCell.appendChild(corBtn);
                tr.appendChild(actionCell);

                tableBody.appendChild(tr);
            });
        }

        const mcModal = document.getElementById("manualCorrectModal");
        const mcForm = document.getElementById("manualCorrectForm");
        const mcStudentInput = document.getElementById("mcStudentName");
        const mcStudentLabel = document.getElementById("mcStudentLabel");
        const mcReasonInput = document.getElementById("mcReason");
        const mcNoteInput = document.getElementById("mcNote");
        const mcConfirmCheck = document.getElementById("mcConfirmCheck");
        const closeMcModalBtn = document.getElementById("closeMcModalBtn");
        const cancelMcModalBtn = document.getElementById("cancelMcModalBtn");

        function openManualCorrectModal(studentName) {
            if (!mcModal || !mcStudentInput) return;
            mcStudentInput.value = studentName || "";
            if (mcStudentLabel) mcStudentLabel.textContent = "Student: " + (studentName || "");
            if (mcReasonInput) mcReasonInput.value = "";
            if (mcNoteInput) mcNoteInput.value = "";
            if (mcConfirmCheck) mcConfirmCheck.checked = false;
            mcModal.hidden = false;
        }

        function closeManualCorrectModal() {
            if (mcModal) mcModal.hidden = true;
        }

        if (closeMcModalBtn) closeMcModalBtn.addEventListener("click", closeManualCorrectModal);
        if (cancelMcModalBtn) cancelMcModalBtn.addEventListener("click", closeManualCorrectModal);
        if (mcForm) {
            mcForm.addEventListener("submit", async function (event) {
                event.preventDefault();
                const lectureId = lectureSelect
                    ? lectureSelect.value
                    : dashboardRoot.getAttribute("data-lecture-id");
                if (!lectureId) {
                    showToast("Select a lecture first");
                    return;
                }
                const payload = {
                    lecture_id: Number(lectureId),
                    student_name: mcStudentInput ? mcStudentInput.value : "",
                    target_status: document.getElementById("mcTargetStatus")?.value || "Approved",
                    reason: (mcReasonInput?.value || "").trim(),
                    teacher_note: (mcNoteInput?.value || "").trim(),
                    confirmed: Boolean(mcConfirmCheck && mcConfirmCheck.checked)
                };
                try {
                    const resp = await fetch("/api/attendance/manual-correct", {
                        method: "POST",
                        headers: {
                            "Content-Type": "application/json",
                            Accept: "application/json",
                            "X-CSRFToken": getCsrfToken()
                        },
                        body: JSON.stringify(payload)
                    });
                    const data = await resp.json();
                    if (!resp.ok) {
                        showToast(data.error || "Could not save correction");
                        return;
                    }
                    showToast(data.message || "Attendance corrected");
                    closeManualCorrectModal();
                    await refreshDashboardData(true);
                } catch (err) {
                    showToast("Network error saving correction");
                }
            });
        }

        let lastCameraHealth = (initialRec && initialRec.camera_health) || "Disconnected";

        function updateCameraPreview(status, camHealth) {
            if (!liveCameraImage) return;

            if (status === "Running") {
                liveCameraImage.style.display = "block";
                if (liveCameraPlaceholder) {
                    liveCameraPlaceholder.hidden = true;
                }
                if (liveCameraMessage) {
                    if (camHealth === "Reconnecting") {
                        liveCameraMessage.textContent = "Camera stream interrupted — attempting automatic reconnection...";
                    } else if (camHealth === "Error") {
                        liveCameraMessage.textContent = "Camera error encountered.";
                    } else {
                        liveCameraMessage.textContent = "Live camera stream active.";
                    }
                }

                if (!liveCameraImage.getAttribute("src") || (lastCameraHealth === "Reconnecting" && camHealth === "Connected")) {
                    liveCameraImage.src = "/video_feed?ts=" + Date.now();
                }
            } else {
                liveCameraImage.style.display = "none";
                liveCameraImage.removeAttribute("src");

                if (liveCameraPlaceholder) {
                    liveCameraPlaceholder.hidden = false;
                }
                if (liveCameraMessage) {
                    liveCameraMessage.textContent =
                        camHealth === "Error"
                            ? "Camera unavailable. Check connection and try again."
                            : "Start Recognition to view the live camera.";
                }
            }
            lastCameraHealth = camHealth || lastCameraHealth;
        }

        function updateRecognitionUI(rec, overrideMessage, isError) {
            if (!rec) return;
            const status = rec.status || "Not Started";
            const camHealth = rec.camera_health || (status === "Running" ? "Connected" : "Disconnected");
            updateCameraPreview(status, camHealth);
            if (recStatusBadge) {
                recStatusBadge.textContent = status;
                if (status === "Running") {
                    recStatusBadge.className = "badge badge-present";
                } else if (status === "Stopped") {
                    recStatusBadge.className = "badge badge-rejected";
                } else {
                    recStatusBadge.className = "badge badge-neutral";
                }
            }

            if (camHealthBadge) {
                camHealthBadge.textContent = "Camera: " + camHealth;
                if (camHealth === "Connected") {
                    camHealthBadge.className = "badge badge-present";
                } else if (camHealth === "Reconnecting") {
                    camHealthBadge.className = "badge badge-late";
                } else if (camHealth === "Error") {
                    camHealthBadge.className = "badge badge-absent";
                } else {
                    camHealthBadge.className = "badge badge-neutral";
                }
            }

            if (camHealthMeta) {
                const parts = [];
                parts.push(rec.camera_source || "Local Webcam");
                parts.push("Last frame: " + (rec.last_frame_at ? formatDateTime12h(rec.last_frame_at) : "—"));
                if (rec.reconnect_attempts) {
                    parts.push("Reconnect attempts: " + rec.reconnect_attempts + "/" + (rec.max_reconnect_attempts || 3));
                }
                if (rec.health_message) {
                    parts.push(rec.health_message);
                }
                camHealthMeta.textContent = parts.join(" · ");
            }

            if (startBtn) {
                startBtn.disabled = status === "Running" || Boolean(rec.camera_busy);
            }
            if (stopBtn) {
                stopBtn.disabled = status !== "Running";
            }

            if (recStatusMsg) {
                recStatusMsg.classList.remove("error");
                if (overrideMessage) {
                    recStatusMsg.textContent = overrideMessage;
                    if (isError) recStatusMsg.classList.add("error");
                } else if (rec.error) {
                    recStatusMsg.textContent = rec.error;
                    recStatusMsg.classList.add("error");
                } else if (rec.message) {
                    recStatusMsg.textContent = rec.message;
                } else if (rec.events && rec.events.length > 0) {
                    recStatusMsg.textContent = formatTime12h(rec.events[0].time) + " — " + rec.events[0].message;
                }
            }

            if (autoSchedulerBtn && typeof rec.auto_scheduler_enabled === "boolean") {
                const on = rec.auto_scheduler_enabled;
                autoSchedulerBtn.setAttribute("data-enabled", String(on));
                autoSchedulerBtn.textContent = "Auto-Start: " + (on ? "ON" : "OFF");
                autoSchedulerBtn.className = "btn btn-sm " + (on ? "btn-approve" : "btn-secondary");
            }

            if (status === "Running") {
                stopIdlePolling();
                startPolling();
            } else {
                stopPolling();
                if (rec.auto_scheduler_enabled) {
                    startIdlePolling();
                }
            }
        }

        updateCameraPreview(initialRec.status || "Not Started", initialRec.camera_health || "Disconnected");

        function startPolling() {
            if (pollTimer !== null) return;
            pollTimer = window.setInterval(function () {
                refreshDashboardData(true);
            }, 2500);
        }

        function stopPolling() {
            if (pollTimer !== null) {
                window.clearInterval(pollTimer);
                pollTimer = null;
            }
        }

        function startIdlePolling() {
            if (idlePollTimer !== null) return;
            idlePollTimer = window.setInterval(function () {
                refreshDashboardData(true);
            }, 5000);
        }

        function stopIdlePolling() {
            if (idlePollTimer !== null) {
                window.clearInterval(idlePollTimer);
                idlePollTimer = null;
            }
        }

        async function refreshDashboardData(silent) {
            const selectedId = lectureSelect
                ? lectureSelect.value
                : dashboardRoot.getAttribute("data-lecture-id");
            const selectedDate = dashboardDateSelect
                ? dashboardDateSelect.value
                : (dashboardRoot.getAttribute("data-selected-date") || "");
            const params = new URLSearchParams();
            if (selectedId) params.set("lecture_id", selectedId);
            if (selectedDate) params.set("lecture_date", selectedDate);
            const url = "/api/dashboard" + (params.toString() ? "?" + params.toString() : "");

            try {
                const response = await fetch(url, {
                    headers: { Accept: "application/json" }
                });
                if (response.status === 401) {
                    stopPolling();
                    window.location.href = "/login";
                    return;
                }
                if (!response.ok) {
                    throw new Error("Refresh failed");
                }
                const data = await response.json();
                currentRecords = data.records || [];
                currentRoster = data.roster || [];
                currentReviews = data.pending_reviews || [];
                currentUnknownCaptures = data.unknown_captures || [];
                if (data.all_teacher_students) {
                    allTeacherStudents = data.all_teacher_students;
                }
                currentRecognition = data.recognition || currentRecognition;

                const summary = data.summary || {};
                currentSummary = summary;
                const kpiTotal = document.getElementById("kpiTotalStudents");
                const kpiPresent = document.getElementById("kpiPresent");
                const kpiAbsent = document.getElementById("kpiAbsent");
                const kpiAbsentSub = document.getElementById("kpiAbsentSubhint");
                const kpiReview = document.getElementById("kpiNeedsReview");
                const kpiUnknown = document.getElementById("kpiUnknown");
                const kpiUnknownCap = document.getElementById("kpiUnknownCaptured");
                const lectureBadge = document.getElementById("lectureStatusBadge");

                if (kpiTotal) kpiTotal.textContent = String(summary.total_students ?? 0);
                if (kpiPresent) kpiPresent.textContent = String(summary.present ?? 0);
                if (kpiAbsent) kpiAbsent.textContent = String(summary.absent ?? 0);
                if (kpiAbsentSub) {
                    kpiAbsentSub.textContent = summary.attendance_finalized
                        ? "Finalized"
                        : "Finalized after lecture";
                }
                if (kpiReview) kpiReview.textContent = String(summary.needs_review ?? 0);
                const liveUnk = data.recognition?.unknown_count ?? 0;
                const capUnk = summary.unknown_faces ?? currentUnknownCaptures.length;
                if (kpiUnknown) {
                    kpiUnknown.textContent = String(
                        data.recognition?.status === "Running"
                            ? Math.max(liveUnk, capUnk)
                            : capUnk
                    );
                }
                if (kpiUnknownCap) {
                    const pendingCap = currentUnknownCaptures.filter(function (u) {
                        return u.review_status === "Pending";
                    }).length;
                    kpiUnknownCap.textContent = String(pendingCap) + " pending · " + String(capUnk) + " captured";
                }
                if (lectureBadge && data.selected_lecture) {
                    const eff = data.selected_lecture.effective_status || "Scheduled";
                    lectureBadge.textContent = eff;
                    lectureBadge.className = "badge " + (
                        eff === "Running" ? "badge-present" :
                        eff === "Completed" ? "badge-approved" :
                        eff === "Missed" ? "badge-absent" :
                        eff === "Failed" ? "badge-rejected" : "badge-neutral"
                    );
                }

                if (data.recognition) {
                    const activeId = data.recognition.active_lecture_id;
                    const viewedId = dashboardRoot.getAttribute("data-lecture-id");
                    if (
                        activeId &&
                        viewedId &&
                        String(activeId) !== String(viewedId) &&
                        data.recognition.auto_started
                    ) {
                        window.location.href = "/?lecture_id=" + encodeURIComponent(activeId);
                        return;
                    }
                    updateRecognitionUI(data.recognition);
                }

                renderDashboardRows();
                if (data.analytics) {
                    const ovReg = document.getElementById("ovRegisteredCount");
                    if (ovReg && data.analytics.total_registered_students != null) {
                        ovReg.textContent = String(data.analytics.total_registered_students);
                    }
                    const ovTodayPresent = document.getElementById("ovTodayPresent");
                    if (ovTodayPresent && data.analytics.today_summary) {
                        ovTodayPresent.replaceChildren(
                            document.createTextNode(String(data.analytics.today_summary.present ?? 0) + " ")
                        );
                        const span = document.createElement("span");
                        span.style.fontSize = "13px";
                        span.style.color = "var(--text-muted)";
                        span.style.fontWeight = "500";
                        span.textContent = "present";
                        ovTodayPresent.appendChild(span);
                    }
                    const ovTodaySub = document.getElementById("ovTodaySubhint");
                    if (ovTodaySub && data.analytics.today_summary) {
                        const ts = data.analytics.today_summary;
                        ovTodaySub.textContent =
                            String(ts.absent ?? 0) + " absent · " +
                            String(ts.needs_review ?? 0) + " review · " +
                            String(ts.lectures_total ?? 0) + " lecture(s)";
                    }
                }
                if (activeModalType && (!cardModalBody || !cardModalBody.contains(document.activeElement))) {
                    renderCardModal(activeModalType);
                }
                if (!silent) {
                    showToast("Attendance updated");
                }
            } catch (err) {
                if (!silent) {
                    showToast("Could not refresh attendance");
                }
            }
        }

        async function postRecognitionAction(endpoint) {
            const lectureId = lectureSelect
                ? lectureSelect.value
                : dashboardRoot.getAttribute("data-lecture-id");
            if (!lectureId) {
                showToast("Please select a lecture first");
                return;
            }

            if (startBtn) startBtn.disabled = true;
            if (stopBtn) stopBtn.disabled = true;

            try {
                const response = await fetch(endpoint, {
                    method: "POST",
                    headers: {
                        "Content-Type": "application/json",
                        Accept: "application/json",
                        "X-CSRFToken": getCsrfToken()
                    },
                    body: JSON.stringify({ lecture_id: Number(lectureId) })
                });
                if (response.status === 401) {
                    window.location.href = "/login";
                    return;
                }
                const data = await response.json();
                const message = data.message || data.error || "Action completed.";
                if (data.recognition) {
                    updateRecognitionUI(data.recognition, message, !response.ok);
                } else if (recStatusMsg) {
                    recStatusMsg.textContent = message;
                    recStatusMsg.classList.toggle("error", !response.ok);
                }
                showToast(response.ok ? message : (data.error || "Unable to complete action"));
                await refreshDashboardData(true);
            } catch (err) {
                showToast("Network error while communicating with server");
                await refreshDashboardData(true);
            }
        }

        if (dashboardDateSelect) {
            dashboardDateSelect.addEventListener("change", function () {
                const chosen = dashboardDateSelect.value;
                window.location.href = chosen ? "/?lecture_date=" + encodeURIComponent(chosen) : "/";
            });
        }

        if (lectureSelect) {
            lectureSelect.addEventListener("change", function () {
                const val = lectureSelect.value;
                window.location.href = val ? "/?lecture_id=" + encodeURIComponent(val) : "/";
            });
        }

        if (searchInput) {
            searchInput.addEventListener("input", renderDashboardRows);
        }

        if (statusSelect) {
            statusSelect.addEventListener("change", renderDashboardRows);
        }

        if (refreshBtn) {
            refreshBtn.addEventListener("click", function () {
                refreshDashboardData(false);
            });
        }

        if (startBtn) {
            startBtn.addEventListener("click", function () {
                postRecognitionAction("/api/recognition/start");
            });
        }

        if (stopBtn) {
            stopBtn.addEventListener("click", function () {
                postRecognitionAction("/api/recognition/stop");
            });
        }

        if (autoSchedulerBtn) {
            autoSchedulerBtn.addEventListener("click", async function () {
                const currentlyEnabled = autoSchedulerBtn.getAttribute("data-enabled") === "true";
                try {
                    const resp = await fetch("/api/recognition/auto-scheduler", {
                        method: "POST",
                        headers: {
                            "Content-Type": "application/json",
                            Accept: "application/json",
                            "X-CSRFToken": getCsrfToken()
                        },
                        body: JSON.stringify({ enabled: !currentlyEnabled })
                    });
                    const data = await resp.json();
                    if (resp.ok) {
                        const on = Boolean(data.auto_scheduler_enabled);
                        autoSchedulerBtn.setAttribute("data-enabled", String(on));
                        autoSchedulerBtn.textContent = "Auto-Start: " + (on ? "ON" : "OFF");
                        autoSchedulerBtn.className = "btn btn-sm " + (on ? "btn-approve" : "btn-secondary");
                        showToast("Auto-start " + (on ? "enabled" : "paused"));
                        if (on) {
                            startIdlePolling();
                        } else {
                            stopIdlePolling();
                        }
                    }
                } catch (err) {
                    showToast("Unable to update auto-scheduler setting");
                }
            });
        }

        if (dashGenerateSlotsBtn) {
            dashGenerateSlotsBtn.addEventListener("click", async function () {
                const cls = (document.getElementById("ctxClassInput")?.value || "").trim();
                const div = (document.getElementById("ctxDivisionInput")?.value || "").trim();
                const dt = (document.getElementById("ctxDateInput")?.value || "").trim();
                const stype = document.getElementById("ctxScheduleType")?.value || "Theory";
                if (!cls || !div || !dt) {
                    showToast("Enter class, division, and date first");
                    return;
                }
                try {
                    const resp = await fetch("/api/timetable/generate", {
                        method: "POST",
                        headers: {
                            "Content-Type": "application/json",
                            Accept: "application/json",
                            "X-CSRFToken": getCsrfToken()
                        },
                        body: JSON.stringify({
                            class_name: cls,
                            division: div,
                            schedule_date: dt,
                            schedule_type: stype,
                            subject: cls + " " + stype
                        })
                    });
                    const data = await resp.json();
                    if (!resp.ok) {
                        showToast(data.error || "Failed to generate slots");
                        return;
                    }
                    const params = new URLSearchParams({
                        class_name: cls,
                        division: div,
                        lecture_date: dt
                    });
                    if (data.created && data.created.length > 0) {
                        params.set("lecture_id", String(data.created[0].id));
                    }
                    window.location.href = "/?" + params.toString();
                } catch (err) {
                    showToast("Network error while generating slots");
                }
            });
        }

        if (recoverLectureBtn) {
            recoverLectureBtn.addEventListener("click", async function () {
                const lectureId = dashboardRoot.getAttribute("data-lecture-id");
                if (!lectureId) return;
                try {
                    const resp = await fetch("/api/lectures/" + encodeURIComponent(lectureId) + "/recover", {
                        method: "POST",
                        headers: {
                            "Content-Type": "application/json",
                            Accept: "application/json",
                            "X-CSRFToken": getCsrfToken()
                        },
                        body: JSON.stringify({ duration_minutes: 30 })
                    });
                    const data = await resp.json();
                    if (!resp.ok) {
                        showToast(data.error || "Could not create recovery slot");
                        return;
                    }
                    window.location.href = data.redirect_url || ("/?lecture_id=" + encodeURIComponent(data.lecture_id));
                } catch (err) {
                    showToast("Network error creating recovery slot");
                }
            });
        }

        // Clickable Summary Card Modal
        const cardModal = document.getElementById("cardDetailModal");
        const cardModalTitle = document.getElementById("cardModalTitle");
        const cardModalSubtitle = document.getElementById("cardModalSubtitle");
        const cardModalBody = document.getElementById("cardModalBody");
        const closeCardModalBtn = document.getElementById("closeCardModalBtn");

        function buildTable(headers, rowsData) {
            const wrap = document.createElement("div");
            wrap.className = "table-wrap";
            const table = document.createElement("table");
            table.className = "table";
            const thead = document.createElement("thead");
            const headRow = document.createElement("tr");
            headers.forEach(function (h) {
                const th = document.createElement("th");
                th.textContent = h;
                headRow.appendChild(th);
            });
            thead.appendChild(headRow);
            table.appendChild(thead);

            const tbody = document.createElement("tbody");
            rowsData.forEach(function (cells) {
                const tr = document.createElement("tr");
                cells.forEach(function (cell) {
                    const td = document.createElement("td");
                    if (cell instanceof Node) {
                        td.appendChild(cell);
                    } else if (cell && typeof cell === "object" && "text" in cell) {
                        td.className = cell.cls || "";
                        td.textContent = cell.text;
                    } else {
                        td.textContent = cell == null ? "—" : String(cell);
                    }
                    tr.appendChild(td);
                });
                tbody.appendChild(tr);
            });
            table.appendChild(tbody);
            wrap.appendChild(table);
            return wrap;
        }

        function buildEmptyBox(heading, copy) {
            const box = document.createElement("div");
            box.className = "empty-state";
            const h = document.createElement("h3");
            h.textContent = heading;
            const p = document.createElement("p");
            p.textContent = copy;
            box.appendChild(h);
            box.appendChild(p);
            return box;
        }

        async function handleModalReviewDecision(reviewId, decision) {
            try {
                const resp = await fetch("/api/reviews/" + encodeURIComponent(reviewId) + "/decision", {
                    method: "POST",
                    headers: {
                        "Content-Type": "application/json",
                        Accept: "application/json",
                        "X-CSRFToken": getCsrfToken()
                    },
                    body: JSON.stringify({ decision: decision, teacher_note: "" })
                });
                const data = await resp.json();
                if (!resp.ok) {
                    showToast(data.error || "Could not update review");
                    return;
                }
                showToast("Request marked as " + decision);
                await refreshDashboardData(true);
            } catch (err) {
                showToast("Network error updating review");
            }
        }

        function renderCardModal(cardType) {
            if (!cardModal || !cardModalTitle || !cardModalBody) return;
            const ctxLabel = dashboardRoot.getAttribute("data-context-label") || "";
            if (cardModalSubtitle) cardModalSubtitle.textContent = ctxLabel;
            cardModalBody.replaceChildren();

            if (cardType === "total") {
                cardModalTitle.textContent = "Enrolled Students (" + currentRoster.length + ")";
                if (currentRoster.length === 0) {
                    cardModalBody.appendChild(buildEmptyBox("No enrolled students", "No students are enrolled for this class and division yet."));
                    return;
                }
                const rows = currentRoster.map(function (stu) {
                    const nameEl = document.createElement("strong");
                    nameEl.textContent = stu.student_name;
                    return [
                        nameEl,
                        { text: stu.roll_number || "—", cls: stu.roll_number ? "mono" : "muted" },
                        stu.class_name || "—",
                        stu.division || "—",
                        { text: (stu.created_at || "").slice(0, 10) || "—", cls: "mono" }
                    ];
                });
                cardModalBody.appendChild(buildTable(["Student Name", "Roll Number", "Class", "Division", "Enrolled On"], rows));
            } else if (cardType === "present") {
                const presentRows = currentRecords.filter(function (r) {
                    return r.status === "Present" || r.status === "Late" || r.status === "Approved";
                });
                cardModalTitle.textContent = "Present Students (" + presentRows.length + ")";
                if (presentRows.length === 0) {
                    cardModalBody.appendChild(buildEmptyBox("No present students yet", "No students have recorded valid attendance for this lecture."));
                    return;
                }
                const rows = presentRows.map(function (r) {
                    const nameEl = document.createElement("strong");
                    nameEl.textContent = r.student_name;
                    const badge = document.createElement("span");
                    badge.className = badgeClassForStatus(r.status);
                    badge.textContent = displayStatusText(r.status);
                    return [
                        nameEl,
                        { text: r.roll_number || "—", cls: r.roll_number ? "mono" : "muted" },
                        badge,
                        { text: r.entry_time ? formatTime12h(r.entry_time) : "—", cls: r.entry_time ? "mono" : "muted" },
                        { text: r.last_seen_time ? formatTime12h(r.last_seen_time) : "—", cls: r.last_seen_time ? "mono" : "muted" },
                        r.source || "Camera"
                    ];
                });
                cardModalBody.appendChild(buildTable(["Student Name", "Roll Number", "Status", "Entry Time", "Last Seen", "Source"], rows));
            } else if (cardType === "absent") {
                const absentRows = currentRecords.filter(function (r) {
                    return r.status === "Absent";
                });
                cardModalTitle.textContent = "Absent Students (" + absentRows.length + ")";
                if (absentRows.length === 0) {
                    const msg = currentSummary && currentSummary.attendance_finalized === false
                        ? "Absent counts are finalized once the lecture and attendance processing finish."
                        : "All enrolled students for this lecture are accounted for.";
                    cardModalBody.appendChild(buildEmptyBox("No absent students", msg));
                    return;
                }
                const rows = absentRows.map(function (r) {
                    const nameEl = document.createElement("strong");
                    nameEl.textContent = r.student_name;
                    const badge = document.createElement("span");
                    badge.className = "badge badge-absent";
                    badge.textContent = "Absent";
                    return [
                        nameEl,
                        { text: r.roll_number || "—", cls: r.roll_number ? "mono" : "muted" },
                        r.session_name || "—",
                        badge
                    ];
                });
                cardModalBody.appendChild(buildTable(["Student Name", "Roll Number", "Session", "Status"], rows));
            } else if (cardType === "review") {
                const reviewItems = currentReviews;
                cardModalTitle.textContent = "Review Required (" + reviewItems.length + ")";
                if (reviewItems.length === 0) {
                    const fallbackRows = currentRecords.filter(function (r) { return r.status === "Needs Review"; });
                    if (fallbackRows.length === 0) {
                        cardModalBody.appendChild(buildEmptyBox("No pending reviews", "There are no pending attendance exception requests for this context."));
                        return;
                    }
                }
                const rows = reviewItems.map(function (item) {
                    const nameEl = document.createElement("strong");
                    nameEl.textContent = item.student_name;
                    const actionsWrap = document.createElement("div");
                    actionsWrap.className = "toolbar-group";
                    const approveBtn = document.createElement("button");
                    approveBtn.type = "button";
                    approveBtn.className = "btn btn-approve btn-sm";
                    approveBtn.textContent = "Approve";
                    approveBtn.addEventListener("click", function () {
                        handleModalReviewDecision(item.id, "Approved");
                    });
                    const rejectBtn = document.createElement("button");
                    rejectBtn.type = "button";
                    rejectBtn.className = "btn btn-danger btn-sm";
                    rejectBtn.textContent = "Reject";
                    rejectBtn.addEventListener("click", function () {
                        handleModalReviewDecision(item.id, "Rejected");
                    });
                    actionsWrap.appendChild(approveBtn);
                    actionsWrap.appendChild(rejectBtn);

                    return [
                        nameEl,
                        { text: item.roll_number || "—", cls: item.roll_number ? "mono" : "muted" },
                        (item.request_type || "").replace(/_/g, " "),
                        item.requested_status || "Present",
                        item.reason || "—",
                        actionsWrap
                    ];
                });
                cardModalBody.appendChild(buildTable(["Student Name", "Roll Number", "Type", "Requested", "Reason", "Actions"], rows));
            } else if (cardType === "unknown") {
                const detections = (currentRecognition && currentRecognition.unknown_detections) || [];
                const pendingCapCount = currentUnknownCaptures.filter(function (u) {
                    return u.review_status === "Pending";
                }).length;
                cardModalTitle.textContent =
                    "Unknown Faces (" + detections.length + " live · " + pendingCapCount + " pending review)";

                const note = document.createElement("p");
                note.className = "muted";
                note.style.marginBottom = "12px";
                note.textContent = "Unknown detections are stored separately from enrolled students and never auto-assign attendance or recognition templates.";
                cardModalBody.appendChild(note);

                const liveHeading = document.createElement("h3");
                liveHeading.textContent = "Live Camera Detections";
                liveHeading.style.fontSize = "14px";
                liveHeading.style.marginBottom = "8px";
                cardModalBody.appendChild(liveHeading);

                if (detections.length === 0) {
                    const emptyLive = document.createElement("p");
                    emptyLive.className = "muted";
                    emptyLive.style.marginBottom = "16px";
                    emptyLive.textContent = "No unmatched faces are currently tracked in the active camera feed.";
                    cardModalBody.appendChild(emptyLive);
                } else {
                    const rows = detections.map(function (d) {
                        const badge = document.createElement("span");
                        badge.className = "badge badge-absent";
                        badge.textContent = d.label || "UNKNOWN";
                        return [
                            { text: "#" + d.track_id, cls: "mono" },
                            badge,
                            { text: d.first_seen_at ? formatTime12h(d.first_seen_at) : "—", cls: "mono" },
                            { text: d.last_seen_at ? formatTime12h(d.last_seen_at) : "—", cls: "mono" },
                            { text: String(d.frames_seen || 0) + " frames", cls: "mono" }
                        ];
                    });
                    cardModalBody.appendChild(buildTable(["Track ID", "Label", "First Seen", "Last Seen", "Confidence Frames"], rows));
                }

                const capHeading = document.createElement("h3");
                capHeading.textContent = "Captured Unknown-Face Records (" + currentUnknownCaptures.length + ")";
                capHeading.style.fontSize = "14px";
                capHeading.style.margin = "16px 0 8px";
                cardModalBody.appendChild(capHeading);

                if (currentUnknownCaptures.length === 0) {
                    cardModalBody.appendChild(buildEmptyBox("No captured unknown faces", "Captured unknown face crops for this session will appear here for authorized review."));
                    return;
                }

                const grid = document.createElement("div");
                grid.className = "unknown-capture-grid";
                const studentChoices = allTeacherStudents.length > 0 ? allTeacherStudents : currentRoster;

                currentUnknownCaptures.forEach(function (cap) {
                    const card = document.createElement("div");
                    card.className = "unknown-capture-card";

                    const top = document.createElement("div");
                    top.className = "unknown-capture-top";

                    const img = document.createElement("img");
                    img.className = "unknown-thumb";
                    img.src = "/unknown-faces/" + encodeURIComponent(cap.id) + "/image?t=" + Date.now();
                    img.alt = "Unknown capture #" + cap.id;
                    top.appendChild(img);

                    const meta = document.createElement("div");
                    meta.className = "unknown-meta";
                    const stBadge = document.createElement("span");
                    stBadge.className = cap.review_status === "Pending" || cap.review_status === "Pending Registration"
                        ? "badge badge-pending"
                        : ((cap.review_status === "Matched" || cap.review_status === "Registered") ? "badge badge-approved" : "badge badge-neutral");
                    stBadge.textContent = cap.review_status;
                    meta.appendChild(stBadge);

                    const timeLine = document.createElement("div");
                    timeLine.className = "mono";
                    timeLine.textContent = (cap.capture_date || "") + (cap.capture_time ? " " + formatTime12h(cap.capture_time) : "");
                    meta.appendChild(timeLine);

                    if (cap.matched_student_name) {
                        const matchLine = document.createElement("div");
                        const prefix = cap.review_status === "Registered" ? "Registered: " : "Matched: ";
                        matchLine.textContent = prefix + cap.matched_student_name;
                        meta.appendChild(matchLine);
                    }
                    if (cap.blur_score != null) {
                        const qLine = document.createElement("div");
                        qLine.textContent = "Sharpness: " + cap.blur_score;
                        meta.appendChild(qLine);
                    }
                    top.appendChild(meta);
                    card.appendChild(top);

                    const actions = document.createElement("div");
                    actions.className = "unknown-actions";

                    if (cap.review_status === "Pending" || cap.review_status === "Pending Registration") {
                        const matchRow = document.createElement("div");
                        matchRow.className = "toolbar-group";
                        const selectStu = document.createElement("select");
                        selectStu.className = "select";
                        selectStu.style.flex = "1";
                        const defOpt = document.createElement("option");
                        defOpt.value = "";
                        defOpt.textContent = "Select existing student...";
                        selectStu.appendChild(defOpt);
                        studentChoices.forEach(function (s) {
                            const opt = document.createElement("option");
                            opt.value = s.student_name;
                            opt.textContent = s.student_name + (s.roll_number ? " (" + s.roll_number + ")" : "");
                            selectStu.appendChild(opt);
                        });
                        const matchBtn = document.createElement("button");
                        matchBtn.type = "button";
                        matchBtn.className = "btn btn-approve btn-sm";
                        matchBtn.textContent = "Match";
                        matchBtn.addEventListener("click", async function () {
                            if (!selectStu.value) {
                                showToast("Select a student first");
                                return;
                            }
                            await resolveUnknownCapture(cap.id, {
                                action: "match",
                                matched_student_name: selectStu.value,
                                log_approved_review: true
                            });
                        });
                        matchRow.appendChild(selectStu);
                        matchRow.appendChild(matchBtn);
                        actions.appendChild(matchRow);

                        const btnRow = document.createElement("div");
                        btnRow.className = "toolbar-group";
                        const regBtn = document.createElement("button");
                        regBtn.type = "button";
                        regBtn.className = "btn btn-secondary btn-sm";
                        regBtn.textContent = "Register New";
                        regBtn.addEventListener("click", function () {
                            window.location.href =
                                "/students?register=1&tab=manual&unknown_face_id=" + encodeURIComponent(cap.id);
                        });
                        const disBtn = document.createElement("button");
                        disBtn.type = "button";
                        disBtn.className = "btn btn-secondary btn-sm";
                        disBtn.textContent = "Dismiss";
                        disBtn.addEventListener("click", function () {
                            resolveUnknownCapture(cap.id, { action: "dismiss" });
                        });
                        const delBtn = document.createElement("button");
                        delBtn.type = "button";
                        delBtn.className = "btn btn-danger btn-sm";
                        delBtn.textContent = "Delete";
                        delBtn.addEventListener("click", function () {
                            resolveUnknownCapture(cap.id, { action: "delete" });
                        });
                        btnRow.appendChild(regBtn);
                        btnRow.appendChild(disBtn);
                        btnRow.appendChild(delBtn);
                        actions.appendChild(btnRow);
                    } else {
                        const delBtn = document.createElement("button");
                        delBtn.type = "button";
                        delBtn.className = "btn btn-danger btn-sm";
                        delBtn.textContent = "Delete Capture";
                        delBtn.addEventListener("click", function () {
                            resolveUnknownCapture(cap.id, { action: "delete" });
                        });
                        actions.appendChild(delBtn);
                    }

                    card.appendChild(actions);
                    grid.appendChild(card);
                });
                cardModalBody.appendChild(grid);
            }
        }

        async function resolveUnknownCapture(captureId, payload) {
            try {
                const resp = await fetch("/api/unknown-faces/" + encodeURIComponent(captureId) + "/resolve", {
                    method: "POST",
                    headers: {
                        "Content-Type": "application/json",
                        Accept: "application/json",
                        "X-CSRFToken": getCsrfToken()
                    },
                    body: JSON.stringify(payload)
                });
                const data = await resp.json();
                if (!resp.ok) {
                    showToast(data.error || "Could not update unknown capture");
                    return;
                }
                showToast(data.message || "Updated");
                await refreshDashboardData(true);
                renderCardModal("unknown");
            } catch (err) {
                showToast("Network error updating unknown capture");
            }
        }

        function openCardModal(cardType) {
            if (!cardModal) return;
            activeModalType = cardType;
            renderCardModal(cardType);
            cardModal.hidden = false;
        }

        function closeCardModal() {
            if (!cardModal) return;
            activeModalType = null;
            cardModal.hidden = true;
        }

        document.querySelectorAll("[data-card-type]").forEach(function (cardBtn) {
            cardBtn.addEventListener("click", function () {
                openCardModal(cardBtn.getAttribute("data-card-type"));
            });
        });

        if (closeCardModalBtn) {
            closeCardModalBtn.addEventListener("click", closeCardModal);
        }

        if (cardModal) {
            cardModal.addEventListener("click", function (event) {
                if (event.target === cardModal) {
                    closeCardModal();
                }
            });
            document.addEventListener("keydown", function (event) {
                if (event.key === "Escape" && !cardModal.hidden) {
                    closeCardModal();
                }
            });
        }

        renderDashboardRows();
        if (initialRec && initialRec.status === "Running") {
            startPolling();
        } else if (initialRec && initialRec.auto_scheduler_enabled) {
            startIdlePolling();
        }
    }

    // Lectures page collapsible form & timetable mode tabs
    const lectureFormPanel = document.getElementById("lectureFormPanel");
    if (lectureFormPanel) {
        const openBtn = document.getElementById("openLectureFormBtn");
        const closeBtn = document.getElementById("closeLectureFormBtn");
        const closeBtns = lectureFormPanel.querySelectorAll("[data-close-lecture-form]");
        const tabBtns = lectureFormPanel.querySelectorAll("[data-lecture-tab]");
        const extraForm = document.getElementById("extraLectureForm");
        const ttForm = document.getElementById("timetableGenerateForm");
        const singleForm = document.getElementById("singleLectureForm");
        const ttScheduleType = document.getElementById("ttScheduleType");
        const practicalOptionsGroup = document.getElementById("practicalOptionsGroup");
        const practicalWindowGroup = document.getElementById("practicalWindowGroup");

        function setPanelOpen(isOpen) {
            lectureFormPanel.hidden = !isOpen;
            if (openBtn) {
                openBtn.setAttribute("aria-expanded", String(isOpen));
            }
        }

        function setActiveTab(tabName) {
            tabBtns.forEach(function (btn) {
                const active = btn.getAttribute("data-lecture-tab") === tabName;
                btn.classList.toggle("active", active);
                btn.setAttribute("aria-selected", String(active));
            });
            if (extraForm) extraForm.hidden = tabName !== "extra";
            if (ttForm) ttForm.hidden = tabName !== "timetable";
            if (singleForm) singleForm.hidden = tabName !== "single";
        }

        function syncPracticalVisibility() {
            if (!ttScheduleType) return;
            const showPractical = ttScheduleType.value === "Practical" || ttScheduleType.value === "Full Day";
            if (practicalOptionsGroup) practicalOptionsGroup.hidden = !showPractical;
            if (practicalWindowGroup) practicalWindowGroup.hidden = !showPractical;
        }

        if (openBtn) {
            openBtn.addEventListener("click", function () {
                setPanelOpen(lectureFormPanel.hidden);
            });
        }

        if (closeBtn) {
            closeBtn.addEventListener("click", function () {
                setPanelOpen(false);
            });
        }

        closeBtns.forEach(function (btn) {
            btn.addEventListener("click", function () {
                setPanelOpen(false);
            });
        });

        tabBtns.forEach(function (btn) {
            btn.addEventListener("click", function () {
                setActiveTab(btn.getAttribute("data-lecture-tab"));
            });
        });

        if (ttScheduleType) {
            ttScheduleType.addEventListener("change", syncPracticalVisibility);
            syncPracticalVisibility();
        }
    }

    // Students page registration link panel, tabs, and copy button
    const studentRegisterPanel = document.getElementById("studentRegisterPanel");
    if (studentRegisterPanel) {
        const openStudentBtn = document.getElementById("openStudentPanelBtn");
        const closeStudentBtn = document.getElementById("closeStudentPanelBtn");
        const closeStudentBtns = studentRegisterPanel.querySelectorAll("[data-close-student-panel]");
        const studentTabBtns = studentRegisterPanel.querySelectorAll("[data-student-tab]");
        const linkTab = document.getElementById("studentLinkTab");
        const manualTab = document.getElementById("studentManualTab");

        function setStudentPanelOpen(isOpen) {
            studentRegisterPanel.hidden = !isOpen;
            if (openStudentBtn) {
                openStudentBtn.setAttribute("aria-expanded", String(isOpen));
            }
        }

        function setStudentTab(tabName) {
            studentTabBtns.forEach(function (btn) {
                const active = btn.getAttribute("data-student-tab") === tabName;
                btn.classList.toggle("active", active);
                btn.setAttribute("aria-selected", String(active));
            });
            if (linkTab) linkTab.hidden = tabName !== "link";
            if (manualTab) manualTab.hidden = tabName !== "manual";
        }

        if (openStudentBtn) {
            openStudentBtn.addEventListener("click", function () {
                setStudentPanelOpen(studentRegisterPanel.hidden);
            });
        }

        if (closeStudentBtn) {
            closeStudentBtn.addEventListener("click", function () {
                setStudentPanelOpen(false);
            });
        }

        closeStudentBtns.forEach(function (btn) {
            btn.addEventListener("click", function () {
                setStudentPanelOpen(false);
            });
        });

        studentTabBtns.forEach(function (btn) {
            btn.addEventListener("click", function () {
                setStudentTab(btn.getAttribute("data-student-tab"));
            });
        });

        // Manual student photo upload preview & unknown-face handoff controls
        const manualFormAlert = document.getElementById("manualStudentFormAlert");
        const manualUnknownIdInput = document.getElementById("manualUnknownFaceId");
        const unknownCaptureCard = document.getElementById("unknownCapturePreviewCard");
        const clearUnknownCaptureBtn = document.getElementById("clearUnknownCaptureBtn");
        const manualPhotoGroup = document.getElementById("manualPhotoUploadGroup");
        const stuPhotoInput = document.getElementById("stuPhoto");
        const stuPhotoPreviewWrap = document.getElementById("stuPhotoPreviewWrap");
        const stuPhotoPreviewImg = document.getElementById("stuPhotoPreviewImg");
        const stuPhotoFileName = document.getElementById("stuPhotoFileName");
        const changeStuPhotoBtn = document.getElementById("changeStuPhotoBtn");
        const clearStuPhotoBtn = document.getElementById("clearStuPhotoBtn");
        const manualSubmitBtn = document.getElementById("manualAddSubmitBtn");
        let stuPreviewObjectUrl = null;
        let manualSubmitting = false;

        function showManualFormError(msg) {
            if (!manualFormAlert) return;
            if (!msg) {
                manualFormAlert.hidden = true;
                manualFormAlert.textContent = "";
            } else {
                manualFormAlert.textContent = msg;
                manualFormAlert.hidden = false;
            }
        }

        function clearSelectedStudentPhoto() {
            if (stuPreviewObjectUrl) {
                URL.revokeObjectURL(stuPreviewObjectUrl);
                stuPreviewObjectUrl = null;
            }
            if (stuPhotoInput) stuPhotoInput.value = "";
            if (stuPhotoPreviewImg) stuPhotoPreviewImg.removeAttribute("src");
            if (stuPhotoPreviewWrap) stuPhotoPreviewWrap.hidden = true;
        }

        if (clearUnknownCaptureBtn) {
            clearUnknownCaptureBtn.addEventListener("click", function () {
                if (manualUnknownIdInput) manualUnknownIdInput.value = "";
                if (unknownCaptureCard) unknownCaptureCard.hidden = true;
                if (manualPhotoGroup) manualPhotoGroup.hidden = false;
                showManualFormError("");
            });
        }

        if (stuPhotoInput) {
            stuPhotoInput.addEventListener("change", function () {
                showManualFormError("");
                const file = stuPhotoInput.files && stuPhotoInput.files[0];
                if (!file) {
                    clearSelectedStudentPhoto();
                    return;
                }
                const lowerName = (file.name || "").toLowerCase();
                if (!/\.(jpe?g|png)$/.test(lowerName)) {
                    clearSelectedStudentPhoto();
                    showManualFormError("Unsupported image format. Please select a JPG, JPEG, or PNG photo.");
                    return;
                }
                if (file.size > 2 * 1024 * 1024) {
                    clearSelectedStudentPhoto();
                    showManualFormError("Selected photo exceeds the 2 MB size limit.");
                    return;
                }
                if (stuPreviewObjectUrl) {
                    URL.revokeObjectURL(stuPreviewObjectUrl);
                }
                stuPreviewObjectUrl = URL.createObjectURL(file);
                if (stuPhotoPreviewImg) stuPhotoPreviewImg.src = stuPreviewObjectUrl;
                if (stuPhotoFileName) {
                    const kb = Math.max(1, Math.round(file.size / 1024));
                    stuPhotoFileName.textContent = file.name + " (" + kb + " KB)";
                }
                if (stuPhotoPreviewWrap) stuPhotoPreviewWrap.hidden = false;
            });
        }

        if (changeStuPhotoBtn && stuPhotoInput) {
            changeStuPhotoBtn.addEventListener("click", function () {
                stuPhotoInput.click();
            });
        }

        if (clearStuPhotoBtn) {
            clearStuPhotoBtn.addEventListener("click", function () {
                clearSelectedStudentPhoto();
                showManualFormError("");
            });
        }

        if (manualTab) {
            manualTab.addEventListener("submit", function (evt) {
                if (manualSubmitting) {
                    evt.preventDefault();
                    return;
                }
                showManualFormError("");
                const hasUnknown = Boolean(manualUnknownIdInput && manualUnknownIdInput.value.trim());
                const hasPhoto = Boolean(stuPhotoInput && stuPhotoInput.files && stuPhotoInput.files.length > 0);
                if (!hasUnknown && !hasPhoto) {
                    evt.preventDefault();
                    showManualFormError("Please upload a student photo (JPG, JPEG, or PNG).");
                    return;
                }
                manualSubmitting = true;
                if (manualSubmitBtn) {
                    manualSubmitBtn.disabled = true;
                    manualSubmitBtn.textContent = "Enrolling...";
                }
            });
        }

        // Multi-sample preview/remove for Unknown Face -> Register New
        const addSamplesInput = document.getElementById("additionalPhotosInput");
        const addSamplesGrid = document.getElementById("additionalSamplesGrid");
        const unknownSampleBadge = document.getElementById("unknownSampleCountBadge");
        const addSampleFiles = [];

        function syncAdditionalSamplesInput() {
            if (addSamplesInput && typeof DataTransfer !== "undefined") {
                const dt = new DataTransfer();
                addSampleFiles.forEach(function (f) { dt.items.add(f); });
                addSamplesInput.files = dt.files;
            }
            if (unknownSampleBadge) {
                const total = 1 + addSampleFiles.length;
                unknownSampleBadge.textContent =
                    total + " sample(s) ready (1 original + " + addSampleFiles.length + " added)";
            }
            if (addSamplesGrid) {
                addSamplesGrid.replaceChildren();
                addSampleFiles.forEach(function (file, idx) {
                    const card = document.createElement("div");
                    card.style.cssText = "border:1px solid var(--border);border-radius:6px;padding:6px;background:#fff;width:110px;text-align:center;";
                    const img = document.createElement("img");
                    const objUrl = URL.createObjectURL(file);
                    img.src = objUrl;
                    img.alt = "Additional sample " + (idx + 2);
                    img.style.cssText = "width:96px;height:96px;object-fit:cover;border-radius:4px;display:block;margin:0 auto 4px auto;";
                    img.addEventListener("load", function () { URL.revokeObjectURL(objUrl); });
                    const lbl = document.createElement("div");
                    lbl.className = "muted";
                    lbl.style.cssText = "font-size:11px;margin-bottom:4px;";
                    lbl.textContent = "Sample " + (idx + 2);
                    const rmBtn = document.createElement("button");
                    rmBtn.type = "button";
                    rmBtn.className = "btn btn-secondary btn-sm";
                    rmBtn.style.cssText = "padding:2px 6px;font-size:11px;";
                    rmBtn.textContent = "Remove";
                    rmBtn.addEventListener("click", function () {
                        addSampleFiles.splice(idx, 1);
                        syncAdditionalSamplesInput();
                    });
                    card.appendChild(img);
                    card.appendChild(lbl);
                    card.appendChild(rmBtn);
                    addSamplesGrid.appendChild(card);
                });
            }
        }

        if (addSamplesInput) {
            addSamplesInput.addEventListener("change", function () {
                showManualFormError("");
                const picked = Array.from(addSamplesInput.files || []);
                picked.forEach(function (f) {
                    if (addSampleFiles.length >= 5) {
                        showManualFormError("You can add up to 5 additional photos (6 samples total including the original capture).");
                        return;
                    }
                    const lower = (f.name || "").toLowerCase();
                    if (!/\.(jpe?g|png)$/.test(lower)) {
                        showManualFormError("Only JPG, JPEG, or PNG photos are accepted for additional samples.");
                        return;
                    }
                    if (f.size > 2 * 1024 * 1024) {
                        showManualFormError("Each additional photo must be 2 MB or smaller.");
                        return;
                    }
                    addSampleFiles.push(f);
                });
                syncAdditionalSamplesInput();
            });
        }

        const googleSyncBtn = document.getElementById("googleFormSyncBtn");
        const googleSyncFeedback = document.getElementById("googleFormSyncFeedback");
        if (googleSyncBtn) {
            googleSyncBtn.addEventListener("click", async function () {
                googleSyncBtn.disabled = true;
                googleSyncBtn.textContent = "Checking...";
                try {
                    const resp = await fetch("/api/google-form/sync", {
                        method: "POST",
                        headers: {
                            "Accept": "application/json",
                            "X-CSRFToken": getCsrfToken(),
                        },
                    });
                    const data = await resp.json().catch(function () { return {}; });
                    if (googleSyncFeedback) {
                        googleSyncFeedback.hidden = false;
                        googleSyncFeedback.textContent = data.error || data.message || "Google Form sync is not configured yet.";
                        googleSyncFeedback.style.color = data.ok ? "var(--teal)" : "#b45309";
                    }
                } catch (err) {
                    if (googleSyncFeedback) {
                        googleSyncFeedback.hidden = false;
                        googleSyncFeedback.textContent = "Could not reach sync status endpoint.";
                        googleSyncFeedback.style.color = "#b91c1c";
                    }
                } finally {
                    googleSyncBtn.disabled = false;
                    googleSyncBtn.textContent = "Check / Sync Status";
                }
            });
        }

        document.querySelectorAll(".copy-link-btn").forEach(function (btn) {
            btn.addEventListener("click", async function () {
                const url = btn.getAttribute("data-copy-url") || "";
                if (!url) return;
                try {
                    if (navigator.clipboard && navigator.clipboard.writeText) {
                        await navigator.clipboard.writeText(url);
                    } else {
                        const tmp = document.createElement("textarea");
                        tmp.value = url;
                        tmp.setAttribute("readonly", "");
                        tmp.style.position = "absolute";
                        tmp.style.left = "-9999px";
                        document.body.appendChild(tmp);
                        tmp.select();
                        document.execCommand("copy");
                        document.body.removeChild(tmp);
                    }
                    showToast("Registration link copied");
                } catch (err) {
                    showToast("Select the URL field and copy manually");
                }
            });
        });
    }

    // Review Requests page collapsible form, Cancel/Close, and double-submit guard
    const reviewFormPanel = document.getElementById("reviewFormPanel");
    if (reviewFormPanel) {
        const openReviewBtn = document.getElementById("openReviewPanelBtn");
        const closeReviewBtn = document.getElementById("closeReviewPanelBtn");
        const closeReviewBtns = reviewFormPanel.querySelectorAll("[data-close-review-panel]");
        const reviewCreateForm = document.getElementById("reviewCreateForm");
        const reviewFormAlert = document.getElementById("reviewFormAlert");
        const submitReviewBtn = document.getElementById("submitReviewBtn");
        let reviewSubmitting = false;

        function setReviewPanelOpen(isOpen) {
            reviewFormPanel.hidden = !isOpen;
            if (openReviewBtn) {
                openReviewBtn.setAttribute("aria-expanded", String(isOpen));
            }
            if (isOpen) {
                const nameField = document.getElementById("revStudent");
                if (nameField) nameField.focus();
            } else if (reviewFormAlert) {
                reviewFormAlert.hidden = true;
                reviewFormAlert.textContent = "";
            }
        }

        if (openReviewBtn) {
            openReviewBtn.addEventListener("click", function () {
                setReviewPanelOpen(reviewFormPanel.hidden);
            });
        }

        if (closeReviewBtn) {
            closeReviewBtn.addEventListener("click", function () {
                setReviewPanelOpen(false);
            });
        }

        closeReviewBtns.forEach(function (btn) {
            btn.addEventListener("click", function () {
                if (reviewCreateForm) reviewCreateForm.reset();
                setReviewPanelOpen(false);
            });
        });

        if (reviewCreateForm) {
            reviewCreateForm.addEventListener("submit", function (event) {
                if (reviewSubmitting) {
                    event.preventDefault();
                    return;
                }
                const studentVal = (document.getElementById("revStudent")?.value || "").trim();
                const dateVal = (document.getElementById("revDate")?.value || "").trim();
                const lecVal = (document.getElementById("revLecture")?.value || "").trim();
                const reasonVal = (document.getElementById("revReason")?.value || "").trim();

                if (!studentVal || !reasonVal || (!dateVal && !lecVal)) {
                    event.preventDefault();
                    if (reviewFormAlert) {
                        reviewFormAlert.textContent = "Student name, date (or lecture), and reason are required.";
                        reviewFormAlert.hidden = false;
                    }
                    return;
                }

                if (reviewFormAlert) {
                    reviewFormAlert.hidden = true;
                }
                reviewSubmitting = true;
                if (submitReviewBtn) {
                    submitReviewBtn.disabled = true;
                    submitReviewBtn.textContent = "Submitting...";
                }
            });
        }
    }

    // Confirmation prompts on delete forms
    document.querySelectorAll("form[data-confirm]").forEach(function (form) {
        form.addEventListener("submit", function (event) {
            const msg = form.getAttribute("data-confirm");
            if (msg && !window.confirm(msg)) {
                event.preventDefault();
            }
        });
    });

    // Semester Timetable page (Semester CRUD, OCR Editable Preview, Manual Slot Editor)
    const ttRoot = document.getElementById("timetablePageRoot");
    if (ttRoot) {
        const replaceTtBtn = document.getElementById("replaceActiveTimetableBtn");
        if (replaceTtBtn) {
            replaceTtBtn.addEventListener("click", function () {
                const uploadSection = document.getElementById("uploadTimetableSection");
                const fileInput = document.getElementById("ocrImageFile");
                if (uploadSection) {
                    uploadSection.scrollIntoView({ behavior: "smooth", block: "start" });
                }
                if (fileInput) {
                    window.setTimeout(function () { fileInput.focus(); }, 250);
                }
                showToast("Upload a new timetable file to preview and replace the active schedule.");
            });
        }

        const semSwitcher = document.getElementById("semesterSwitcher");
        const semForm = document.getElementById("semesterForm");
        const toggleSemBtn = document.getElementById("toggleSemesterFormBtn");
        const cancelSemBtn = document.getElementById("cancelSemesterFormBtn");
        const editSemBtn = document.getElementById("editCurrentSemesterBtn");

        if (semSwitcher) {
            semSwitcher.addEventListener("change", function () {
                const val = semSwitcher.value;
                window.location.href = val ? "/timetable?semester_id=" + encodeURIComponent(val) : "/timetable";
            });
        }

        if (toggleSemBtn && semForm) {
            toggleSemBtn.addEventListener("click", function () {
                document.getElementById("semIdInput").value = "";
                document.getElementById("semName").value = "";
                document.getElementById("semNotes").value = "";
                semForm.hidden = !semForm.hidden;
            });
        }
        if (cancelSemBtn && semForm) {
            cancelSemBtn.addEventListener("click", function () {
                semForm.hidden = true;
            });
        }
        if (editSemBtn && semForm) {
            editSemBtn.addEventListener("click", function () {
                document.getElementById("semIdInput").value = editSemBtn.getAttribute("data-id") || "";
                document.getElementById("semName").value = editSemBtn.getAttribute("data-name") || "";
                document.getElementById("semClass").value = editSemBtn.getAttribute("data-class") || "";
                document.getElementById("semDiv").value = editSemBtn.getAttribute("data-division") || "";
                document.getElementById("semStart").value = editSemBtn.getAttribute("data-start") || "";
                document.getElementById("semEnd").value = editSemBtn.getAttribute("data-end") || "";
                document.getElementById("semNotes").value = editSemBtn.getAttribute("data-notes") || "";
                document.getElementById("semActiveCheck").checked = editSemBtn.getAttribute("data-active") === "1";
                semForm.hidden = false;
            });
        }

        const ocrForm = document.getElementById("ocrUploadForm");
        const ocrSubmitBtn = document.getElementById("ocrUploadSubmitBtn");
        const ocrStatus = document.getElementById("ocrUploadStatus");
        const ocrUploadAlert = document.getElementById("ocrUploadAlert");
        const semId = ttRoot.getAttribute("data-semester-id") || "";
        const existingSlotCount = Number(ttRoot.getAttribute("data-existing-count") || "0");

        function showUploadAlert(msg, kind) {
            if (!ocrUploadAlert) return;
            ocrUploadAlert.className = "alert alert-" + (kind || "info");
            ocrUploadAlert.textContent = msg;
            ocrUploadAlert.hidden = false;
        }

        if (ocrForm) {
            ocrForm.addEventListener("submit", async function (event) {
                event.preventDefault();
                const fileInput = document.getElementById("ocrImageFile");
                if (!fileInput || !fileInput.files || !fileInput.files.length) {
                    showUploadAlert("Please select a timetable PDF or image file first.", "error");
                    return;
                }
                if (existingSlotCount > 0) {
                    const proceed = window.confirm(
                        "This semester already has " + existingSlotCount +
                        " configured weekly slot(s). Uploading a new timetable will replace the future active schedule while preserving all historical lectures and attendance. Continue?"
                    );
                    if (!proceed) return;
                }
                if (ocrUploadAlert) ocrUploadAlert.hidden = true;
                if (ocrSubmitBtn) {
                    ocrSubmitBtn.disabled = true;
                    ocrSubmitBtn.textContent = "Uploading & Integrating...";
                }
                if (ocrStatus) ocrStatus.textContent = "Extracting, validating, and saving timetable...";

                try {
                    const response = await fetch(ocrForm.action, {
                        method: "POST",
                        body: new FormData(ocrForm),
                        headers: { Accept: "application/json" },
                        credentials: "same-origin"
                    });
                    const result = await response.json().catch(function () { return {}; });
                    if (!response.ok || !result.ok) {
                        throw new Error(result.error || "Timetable could not be integrated automatically.");
                    }

                    showUploadAlert(result.message || "Timetable saved and synced with the scheduler.", "success");
                    showToast(result.already_active
                        ? "Timetable is already active"
                        : "Timetable activated (" + (result.saved_count ?? 0) + " slots)");
                    const targetSem = result.semester_id || semId;
                    const nextUrl = targetSem
                        ? "/timetable?semester_id=" + encodeURIComponent(targetSem)
                        : "/timetable";
                    window.setTimeout(function () {
                        window.location.href = nextUrl;
                    }, 350);
                } catch (error) {
                    const msg = error.message || "Timetable upload failed.";
                    showUploadAlert(msg, "error");
                    if (ocrStatus) ocrStatus.textContent = "";
                    if (ocrSubmitBtn) {
                        ocrSubmitBtn.disabled = false;
                        ocrSubmitBtn.textContent = "Upload & Integrate Timetable";
                    }
                }
            });
        }

        // Manual Slot Add / Edit
        const manualPanel = document.getElementById("manualSlotPanel");
        const openManualBtn = document.getElementById("openManualSlotBtn");
        const cancelManualBtn = document.getElementById("cancelManualSlotBtn");
        const manualForm = document.getElementById("manualSlotForm");
        const manualAlert = document.getElementById("manualSlotAlert");

        if (openManualBtn && manualPanel) {
            openManualBtn.addEventListener("click", function () {
                document.getElementById("msEntryId").value = "";
                if (manualAlert) manualAlert.hidden = true;
                manualPanel.hidden = !manualPanel.hidden;
            });
        }
        if (cancelManualBtn && manualPanel) {
            cancelManualBtn.addEventListener("click", function () {
                manualPanel.hidden = true;
            });
        }
        document.querySelectorAll(".edit-tt-entry-btn").forEach(function (btn) {
            btn.addEventListener("click", function () {
                try {
                    const ent = JSON.parse(btn.getAttribute("data-entry") || "{}");
                    document.getElementById("msEntryId").value = ent.id || "";
                    document.getElementById("msDay").value = String(ent.day_of_week ?? 0);
                    document.getElementById("msSubject").value = ent.subject || "";
                    document.getElementById("msStart").value = ent.start_time || "09:00";
                    document.getElementById("msEnd").value = ent.end_time || "10:00";
                    syncTimeInputHint(document.getElementById("msStart"));
                    syncTimeInputHint(document.getElementById("msEnd"));
                    document.getElementById("msType").value = ent.lecture_type || "Theory";
                    document.getElementById("msRoom").value = ent.room || "";
                    document.getElementById("msClass").value = ent.class_name || defaultClass;
                    document.getElementById("msDiv").value = ent.division || defaultDiv;
                    document.getElementById("msEffFrom").value = ent.effective_from || "";
                    document.getElementById("msEffTo").value = ent.effective_to || "";
                    if (document.getElementById("msTeacher")) {
                        document.getElementById("msTeacher").value = ent.assigned_teacher || "";
                    }
                    document.getElementById("msNotes").value = ent.notes || "";
                    if (manualAlert) manualAlert.hidden = true;
                    if (manualPanel) manualPanel.hidden = false;
                } catch (e) {}
            });
        });

        if (manualForm) {
            manualForm.addEventListener("submit", async function (event) {
                event.preventDefault();
                if (manualAlert) manualAlert.hidden = true;
                const entryIdVal = document.getElementById("msEntryId")?.value || "";
                const payload = {
                    id: entryIdVal ? Number(entryIdVal) : null,
                    semester_id: semId ? Number(semId) : null,
                    day_of_week: Number(document.getElementById("msDay")?.value ?? 0),
                    subject: document.getElementById("msSubject")?.value || "",
                    start_time: document.getElementById("msStart")?.value || "",
                    end_time: document.getElementById("msEnd")?.value || "",
                    lecture_type: document.getElementById("msType")?.value || "Theory",
                    room: document.getElementById("msRoom")?.value || "",
                    class_name: document.getElementById("msClass")?.value || defaultClass,
                    division: document.getElementById("msDiv")?.value || defaultDiv,
                    effective_from: document.getElementById("msEffFrom")?.value || "",
                    effective_to: document.getElementById("msEffTo")?.value || "",
                    assigned_teacher: document.getElementById("msTeacher")?.value || "",
                    notes: document.getElementById("msNotes")?.value || ""
                };
                try {
                    const resp = await fetch("/api/timetable/entries", {
                        method: "POST",
                        headers: {
                            "Content-Type": "application/json",
                            Accept: "application/json",
                            "X-CSRFToken": getCsrfToken()
                        },
                        body: JSON.stringify(payload)
                    });
                    const data = await resp.json();
                    if (!resp.ok) {
                        if (manualAlert) {
                            manualAlert.textContent = data.error || "Unable to save timetable slot.";
                            manualAlert.hidden = false;
                        }
                        return;
                    }
                    showToast("Timetable slot saved");
                    window.location.href = semId ? "/timetable?semester_id=" + encodeURIComponent(semId) : "/timetable";
                } catch (err) {
                    if (manualAlert) {
                        manualAlert.textContent = "Network error saving timetable slot.";
                        manualAlert.hidden = false;
                    }
                }
            });
        }
    }

    // Holidays page (Impact Preview + Edit Form)
    const holRoot = document.getElementById("holidaysPageRoot");
    if (holRoot) {
        const holForm = document.getElementById("holidayForm");
        const holImpactBox = document.getElementById("holidayImpactBox");
        const holImpactSummary = document.getElementById("holidayImpactSummary");
        const previewHolBtn = document.getElementById("previewHolidayBtn");
        const resetHolBtn = document.getElementById("resetHolidayFormBtn");
        const holTitle = document.getElementById("holidayFormTitle");
        let lastPreviewKey = "";

        async function runHolidayImpactCheck() {
            const sDate = document.getElementById("holStart")?.value || "";
            const eDate = document.getElementById("holEnd")?.value || sDate;
            if (!sDate) return null;
            const resp = await fetch("/api/holidays/preview", {
                method: "POST",
                headers: {
                    "Content-Type": "application/json",
                    Accept: "application/json",
                    "X-CSRFToken": getCsrfToken()
                },
                body: JSON.stringify({ start_date: sDate, end_date: eDate })
            });
            const data = await resp.json();
            lastPreviewKey = sDate + "|" + eDate;
            if (!resp.ok) {
                showToast(data.error || "Invalid date range");
                return null;
            }
            if (data.requires_decision) {
                if (holImpactSummary) {
                    holImpactSummary.textContent =
                        "Warning: " + data.lecture_count + " existing lecture(s) and " +
                        data.attendance_count + " attendance record(s) exist in " +
                        data.start_date + " to " + data.end_date + ". Choose how to handle them:";
                }
                if (holImpactBox) holImpactBox.hidden = false;
            } else {
                if (holImpactBox) holImpactBox.hidden = true;
                showToast("No conflicting lectures in this date range");
            }
            return data;
        }

        if (previewHolBtn) {
            previewHolBtn.addEventListener("click", runHolidayImpactCheck);
        }

        if (holForm) {
            holForm.addEventListener("submit", async function (event) {
                const sDate = document.getElementById("holStart")?.value || "";
                const eDate = document.getElementById("holEnd")?.value || sDate;
                const key = sDate + "|" + eDate;
                if (key !== lastPreviewKey) {
                    event.preventDefault();
                    const impact = await runHolidayImpactCheck();
                    if (impact && !impact.requires_decision) {
                        holForm.submit();
                    }
                }
            });
        }

        document.querySelectorAll(".edit-holiday-btn").forEach(function (btn) {
            btn.addEventListener("click", function () {
                try {
                    const h = JSON.parse(btn.getAttribute("data-holiday") || "{}");
                    document.getElementById("holEditId").value = h.id || "";
                    document.getElementById("holName").value = h.name || "";
                    document.getElementById("holType").value = h.holiday_type || "Public Holiday";
                    document.getElementById("holStart").value = h.start_date || "";
                    document.getElementById("holEnd").value = h.end_date || h.start_date || "";
                    document.getElementById("holReason").value = h.reason || "";
                    if (holTitle) holTitle.textContent = "Edit Holiday: " + (h.name || "");
                    if (resetHolBtn) resetHolBtn.hidden = false;
                    lastPreviewKey = "";
                    window.scrollTo({ top: 0, behavior: "smooth" });
                } catch (e) {}
            });
        });

        if (resetHolBtn && holForm) {
            resetHolBtn.addEventListener("click", function () {
                holForm.reset();
                document.getElementById("holEditId").value = "";
                if (holTitle) holTitle.textContent = "Add College Holiday / Vacation";
                if (holImpactBox) holImpactBox.hidden = true;
                resetHolBtn.hidden = true;
            });
        }
    }

    // Settings page DB restore confirmation panel
    const restorePanel = document.getElementById("restoreConfirmPanel");
    if (restorePanel) {
        const fnameInput = document.getElementById("restoreFilenameInput");
        const fnameDisplay = document.getElementById("restoreFilenameDisplay");
        const confirmNameInput = document.getElementById("confirmRestoreName");
        const cancelRestoreBtn = document.getElementById("cancelRestoreBtn");

        document.querySelectorAll(".open-restore-btn").forEach(function (btn) {
            btn.addEventListener("click", function () {
                const fname = btn.getAttribute("data-backup-file") || "";
                if (fnameInput) fnameInput.value = fname;
                if (fnameDisplay) fnameDisplay.textContent = fname;
                if (confirmNameInput) confirmNameInput.value = "";
                restorePanel.hidden = false;
                restorePanel.scrollIntoView({ behavior: "smooth", block: "center" });
            });
        });

        if (cancelRestoreBtn) {
            cancelRestoreBtn.addEventListener("click", function () {
                restorePanel.hidden = true;
            });
        }
    }

    // Advanced Attendance History Page
    const historyRoot = document.getElementById("historyRoot");
    if (historyRoot) {
        const filterForm = document.getElementById("historyFilterForm");
        const periodSel = document.getElementById("histPeriod");
        const singleDateGroup = document.getElementById("histSingleDateGroup");
        const fromDateGroup = document.getElementById("histFromDateGroup");
        const toDateGroup = document.getElementById("histToDateGroup");
        const dateInput = document.getElementById("histDate");
        const dateFromInput = document.getElementById("histDateFrom");
        const dateToInput = document.getElementById("histDateTo");
        const statusSel = document.getElementById("histStatus");
        const searchInput = document.getElementById("histSearch");
        const subjectSel = document.getElementById("histSubject");
        const lectureSel = document.getElementById("histLecture");
        const sortSel = document.getElementById("histSort");
        const perPageSel = document.getElementById("histPerPage");
        const applyBtn = document.getElementById("historyApplyBtn");
        const resetBtn = document.getElementById("historyResetBtn");
        const loadingInd = document.getElementById("historyLoadingIndicator");
        const validationAlert = document.getElementById("historyValidationAlert");
        const activeRangeLabel = document.getElementById("historyActiveRangeLabel");
        const exportCsvBtn = document.getElementById("historyExportCsvBtn");
        const exportPdfBtn = document.getElementById("historyExportPdfBtn");
        const resultsContainer = document.getElementById("historyResultsContainer");
        const quickChips = document.querySelectorAll("[data-quick-preset]");

        const detailModal = document.getElementById("historyDetailModal");
        const detailTitle = document.getElementById("historyDetailTitle");
        const detailSubtitle = document.getElementById("historyDetailSubtitle");
        const detailBody = document.getElementById("historyDetailBody");
        const closeDetailBtn = document.getElementById("closeHistoryDetailBtn");

        const todayStr = historyRoot.getAttribute("data-today") || "";
        const yesterdayStr = historyRoot.getAttribute("data-yesterday") || "";
        const weekStartStr = historyRoot.getAttribute("data-week-start") || "";
        const monthStartStr = historyRoot.getAttribute("data-month-start") || "";

        let activePage = 1;
        try {
            const initFilters = JSON.parse(historyRoot.getAttribute("data-initial-filters") || "{}");
            if (initFilters.page) activePage = Number(initFilters.page) || 1;
        } catch (err) {
            activePage = 1;
        }

        function histStatusBadgeClass(status) {
            switch (status) {
                case "Present":
                    return "badge badge-present";
                case "Late":
                    return "badge badge-late";
                case "Approved":
                    return "badge badge-approved";
                case "Absent":
                    return "badge badge-absent";
                case "Needs Review":
                    return "badge badge-review";
                case "Pending":
                    return "badge badge-neutral";
                default:
                    return "badge badge-neutral";
            }
        }

        function histStatusDisplay(status) {
            if (status === "Needs Review") return "Review Required";
            return status || "Pending";
        }

        function histLectureBadgeClass(lecStatus) {
            if (lecStatus === "Completed") return "badge badge-present";
            if (lecStatus === "Running") return "badge badge-approved";
            if (lecStatus === "Missed" || lecStatus === "Failed") return "badge badge-late";
            return "badge badge-neutral";
        }

        function histLectureBadgeText(lecStatus) {
            if (lecStatus === "Missed" || lecStatus === "Failed") return "No Camera Record";
            return lecStatus || "Scheduled";
        }

        function showValidationError(message) {
            if (!validationAlert) return;
            if (!message) {
                validationAlert.textContent = "";
                validationAlert.hidden = true;
            } else {
                validationAlert.textContent = message;
                validationAlert.hidden = false;
            }
        }

        function setLoading(isLoading) {
            if (loadingInd) loadingInd.hidden = !isLoading;
            if (applyBtn) applyBtn.disabled = isLoading;
        }

        function syncPeriodVisibility() {
            const p = periodSel ? periodSel.value : "day";
            const isCustom = p === "custom";
            if (singleDateGroup) singleDateGroup.hidden = isCustom;
            if (fromDateGroup) fromDateGroup.hidden = !isCustom;
            if (toDateGroup) toDateGroup.hidden = !isCustom;
            if (dateInput) dateInput.disabled = isCustom;
            if (dateFromInput) dateFromInput.disabled = !isCustom;
            if (dateToInput) dateToInput.disabled = !isCustom;

            if (isCustom) {
                const fallback = (dateInput && dateInput.value) || todayStr;
                if (dateFromInput && !dateFromInput.value && fallback) {
                    dateFromInput.value = fallback;
                }
                if (dateToInput && !dateToInput.value && fallback) {
                    dateToInput.value = fallback;
                }
            }
        }

        function updateQuickChipHighlight(filters) {
            quickChips.forEach(function (chip) {
                const preset = chip.getAttribute("data-quick-preset");
                let isActive = false;
                if (preset === "today") {
                    isActive = filters.period === "day" && filters.date === todayStr;
                } else if (preset === "yesterday") {
                    isActive = filters.period === "day" && filters.date === yesterdayStr;
                } else if (preset === "week") {
                    isActive = filters.period === "week" && filters.date_from === weekStartStr;
                } else if (preset === "month") {
                    isActive = filters.period === "month" && filters.date_from === monthStartStr;
                }
                chip.classList.toggle("active", isActive);
            });
        }

        function buildHistoryParams(pageNum) {
            const params = new URLSearchParams();
            const p = periodSel ? periodSel.value : "day";
            params.set("period", p);
            if (p === "custom") {
                if (dateFromInput && dateFromInput.value) params.set("date_from", dateFromInput.value);
                if (dateToInput && dateToInput.value) params.set("date_to", dateToInput.value);
            } else {
                if (dateInput && dateInput.value) params.set("date", dateInput.value);
            }
            if (statusSel && statusSel.value) params.set("status", statusSel.value);
            if (searchInput && searchInput.value.trim()) params.set("q", searchInput.value.trim());
            if (subjectSel && subjectSel.value) params.set("subject", subjectSel.value);
            if (lectureSel && lectureSel.value) params.set("lecture_id", lectureSel.value);
            if (sortSel && sortSel.value) params.set("sort", sortSel.value);
            if (perPageSel && perPageSel.value) params.set("per_page", perPageSel.value);
            if (pageNum && pageNum > 1) params.set("page", String(pageNum));
            return params;
        }

        function validateClientFilters() {
            const p = periodSel ? periodSel.value : "day";
            if (p === "custom") {
                const df = dateFromInput ? dateFromInput.value.trim() : "";
                const dt = dateToInput ? dateToInput.value.trim() : "";
                if (!df && !dt) {
                    return "Please select a 'From' or 'To' date for a custom date range.";
                }
                if (df && dt && dt < df) {
                    return "'To' date must be on or after 'From' date.";
                }
            } else if (dateInput && !dateInput.value.trim()) {
                return "Please choose a valid date.";
            }
            return null;
        }

        function updateSummaryCards(summary) {
            const setText = function (id, val) {
                const el = document.getElementById(id);
                if (el) el.textContent = String(val);
            };
            setText("histSumTotal", summary.total ?? 0);
            setText(
                "histSumScope",
                (summary.unique_students ?? 0) + " student(s) · " + (summary.unique_lectures ?? 0) + " lecture(s)"
            );
            setText("histSumAttended", summary.attended ?? 0);
            setText(
                "histSumAttendedDetail",
                (summary.present ?? 0) + " on time · " + (summary.late ?? 0) + " late · " + (summary.approved ?? 0) + " approved"
            );
            setText("histSumAbsent", summary.absent ?? 0);
            setText(
                "histSumRate",
                summary.attendance_rate !== null && summary.attendance_rate !== undefined
                    ? "Finalized rate: " + summary.attendance_rate + "%"
                    : "Finalized absences only"
            );
            setText("histSumPending", summary.pending ?? 0);
            setText(
                "histSumPendingDetail",
                (summary.missing_camera_pending ?? 0) > 0
                    ? "Includes " + summary.missing_camera_pending + " unrecorded/missed slot(s)"
                    : "Unfinalized or active slots"
            );
            setText("histSumReview", summary.needs_review ?? 0);
        }

        function updateExportLinks(exportParams) {
            const q = new URLSearchParams();
            Object.keys(exportParams || {}).forEach(function (k) {
                const v = exportParams[k];
                if (v !== null && v !== undefined && v !== "") {
                    q.set(k, String(v));
                }
            });
            const qs = q.toString();
            if (exportCsvBtn) {
                exportCsvBtn.href = qs ? "/history/export.csv?" + qs : "/history/export.csv";
            }
            if (exportPdfBtn) {
                exportPdfBtn.href = qs ? "/history/export.pdf?" + qs : "/history/export.pdf";
            }
        }

        function updateActiveRangeBanner(filters) {
            if (!activeRangeLabel) return;
            activeRangeLabel.replaceChildren();
            if (filters.date_from && filters.date_to && filters.date_from === filters.date_to) {
                activeRangeLabel.appendChild(document.createTextNode("Showing single day: "));
                const strong = document.createElement("strong");
                strong.className = "mono";
                strong.textContent = filters.date_from;
                activeRangeLabel.appendChild(strong);
                activeRangeLabel.appendChild(document.createTextNode(" (IST)"));
            } else {
                activeRangeLabel.appendChild(document.createTextNode("Showing range: "));
                const s1 = document.createElement("strong");
                s1.className = "mono";
                s1.textContent = filters.date_from || "Start";
                activeRangeLabel.appendChild(s1);
                activeRangeLabel.appendChild(document.createTextNode(" to "));
                const s2 = document.createElement("strong");
                s2.className = "mono";
                s2.textContent = filters.date_to || "Latest";
                activeRangeLabel.appendChild(s2);
                activeRangeLabel.appendChild(document.createTextNode(" (IST)"));
            }
        }

        function createMiniStat(label, value, extraClass) {
            const span = document.createElement("span");
            span.className = "history-mini-stat" + (extraClass ? " " + extraClass : "");
            span.appendChild(document.createTextNode(label + ": "));
            const strong = document.createElement("strong");
            strong.textContent = String(value);
            span.appendChild(strong);
            return span;
        }

        function renderHistoryResults(data) {
            if (!resultsContainer) return;
            resultsContainer.replaceChildren();

            const groups = data.grouped_days || [];
            const pag = data.pagination || { page: 1, per_page: 25, total_records: 0, total_pages: 1 };
            const sum = data.summary || { unique_dates: 0 };
            const flt = data.filters || {};

            if (groups.length === 0) {
                const card = document.createElement("section");
                card.className = "card";
                const empty = document.createElement("div");
                empty.className = "empty-state";
                const h3 = document.createElement("h3");
                h3.textContent = "No attendance history matched your filters";
                const p = document.createElement("p");
                const rangeDesc = flt.date_from && flt.date_to && flt.date_from === flt.date_to
                    ? flt.date_from
                    : (flt.date_from || "start") + " to " + (flt.date_to || "latest");
                p.textContent =
                    "No records were found for " + rangeDesc +
                    (flt.status && flt.status !== "all" ? " with status " + flt.status : "") +
                    ". Try expanding the period to This Week or This Month, or clearing the search and status filters.";

                const actions = document.createElement("div");
                actions.className = "toolbar-group";
                actions.style.justifyContent = "center";

                const btnReset = document.createElement("button");
                btnReset.type = "button";
                btnReset.className = "btn btn-secondary btn-sm";
                btnReset.textContent = "Reset Filters";
                btnReset.addEventListener("click", resetHistoryFilters);

                const btnWeek = document.createElement("button");
                btnWeek.type = "button";
                btnWeek.className = "btn btn-teal btn-sm";
                btnWeek.textContent = "View This Week";
                btnWeek.addEventListener("click", function () {
                    applyQuickPreset("week");
                });

                const btnMonth = document.createElement("button");
                btnMonth.type = "button";
                btnMonth.className = "btn btn-primary btn-sm";
                btnMonth.textContent = "View This Month";
                btnMonth.addEventListener("click", function () {
                    applyQuickPreset("month");
                });

                actions.appendChild(btnReset);
                actions.appendChild(btnWeek);
                actions.appendChild(btnMonth);

                empty.appendChild(h3);
                empty.appendChild(p);
                empty.appendChild(actions);
                card.appendChild(empty);
                resultsContainer.appendChild(card);
                return;
            }

            const bar = document.createElement("div");
            bar.className = "history-results-bar";
            const leftSpan = document.createElement("span");
            leftSpan.className = "muted";
            leftSpan.appendChild(document.createTextNode("Showing "));
            const sRange = document.createElement("strong");
            sRange.className = "mono";
            sRange.textContent = pag.start_index + "–" + pag.end_index;
            leftSpan.appendChild(sRange);
            leftSpan.appendChild(document.createTextNode(" of "));
            const sTot = document.createElement("strong");
            sTot.className = "mono";
            sTot.textContent = String(pag.total_records);
            leftSpan.appendChild(sTot);
            leftSpan.appendChild(document.createTextNode(" matching record(s) across "));
            const sDays = document.createElement("strong");
            sDays.className = "mono";
            sDays.textContent = String(sum.unique_dates ?? groups.length);
            leftSpan.appendChild(sDays);
            leftSpan.appendChild(document.createTextNode(" day(s)"));

            const rightSpan = document.createElement("span");
            rightSpan.className = "muted";
            rightSpan.textContent = "Click Details on any row to inspect the full lecture or student timeline.";
            bar.appendChild(leftSpan);
            bar.appendChild(rightSpan);
            resultsContainer.appendChild(bar);

            const stack = document.createElement("div");
            stack.className = "history-groups-stack";

            groups.forEach(function (grp) {
                const section = document.createElement("section");
                section.className = "card history-date-group";
                section.setAttribute("aria-label", "Attendance for " + grp.date);

                const header = document.createElement("div");
                header.className = "history-date-header";

                const titleRow = document.createElement("div");
                titleRow.className = "history-date-title-row";
                const h3 = document.createElement("h3");
                h3.className = "history-date-title";
                h3.textContent = grp.display_date || grp.date;
                titleRow.appendChild(h3);

                const isoSpan = document.createElement("span");
                isoSpan.className = "mono muted";
                isoSpan.style.fontSize = "12px";
                isoSpan.textContent = grp.date;
                titleRow.appendChild(isoSpan);

                if (grp.is_today) {
                    const bToday = document.createElement("span");
                    bToday.className = "badge badge-approved";
                    bToday.textContent = "Today";
                    titleRow.appendChild(bToday);
                }
                if (grp.is_holiday) {
                    const bHol = document.createElement("span");
                    bHol.className = "badge badge-late";
                    bHol.textContent = "Holiday: " + (grp.off_reason || "Holiday");
                    titleRow.appendChild(bHol);
                } else if (grp.is_weekly_off) {
                    const bOff = document.createElement("span");
                    bOff.className = "badge badge-neutral";
                    bOff.textContent = "Weekly Off (" + (grp.off_reason || "Off") + ")";
                    titleRow.appendChild(bOff);
                }

                const pills = document.createElement("div");
                pills.className = "history-date-pills";
                const gSum = grp.summary || {};
                pills.appendChild(createMiniStat("Records", gSum.total ?? 0, ""));
                pills.appendChild(createMiniStat("Attended", gSum.attended ?? 0, "teal"));
                pills.appendChild(createMiniStat("Absent", gSum.absent ?? 0, "red"));
                if ((gSum.pending ?? 0) > 0) {
                    pills.appendChild(createMiniStat("Pending", gSum.pending, ""));
                }
                if ((gSum.needs_review ?? 0) > 0) {
                    pills.appendChild(createMiniStat("Review", gSum.needs_review, "amber"));
                }

                header.appendChild(titleRow);
                header.appendChild(pills);
                section.appendChild(header);

                const wrap = document.createElement("div");
                wrap.className = "table-wrap";
                const table = document.createElement("table");
                table.className = "table history-table";

                const thead = document.createElement("thead");
                const hTr = document.createElement("tr");
                ["Student", "Subject & Lecture Timing", "Entry / Last Seen", "Status & Source", "Details"].forEach(function (lbl, idx) {
                    const th = document.createElement("th");
                    th.textContent = lbl;
                    if (idx === 4) th.style.textAlign = "right";
                    hTr.appendChild(th);
                });
                thead.appendChild(hTr);
                table.appendChild(thead);

                const tbody = document.createElement("tbody");
                (grp.records || []).forEach(function (row) {
                    const tr = document.createElement("tr");

                    // 1. Student
                    const tdStu = document.createElement("td");
                    const stuBox = document.createElement("div");
                    stuBox.className = "history-student-cell";
                    const stuStrong = document.createElement("strong");
                    stuStrong.textContent = row.student_name || "Unknown";
                    const rollSpan = document.createElement("span");
                    rollSpan.className = "history-roll-chip " + (row.roll_number ? "mono" : "muted");
                    rollSpan.textContent = row.roll_number ? "Roll " + row.roll_number : "No Roll No.";
                    stuBox.appendChild(stuStrong);
                    stuBox.appendChild(rollSpan);
                    tdStu.appendChild(stuBox);
                    tr.appendChild(tdStu);

                    // 2. Subject & timing
                    const tdLec = document.createElement("td");
                    const lecBox = document.createElement("div");
                    lecBox.className = "history-lecture-cell";
                    const subLine = document.createElement("div");
                    subLine.className = "history-subject-line";
                    const subStrong = document.createElement("strong");
                    subStrong.textContent = row.subject || "";
                    const lecBadge = document.createElement("span");
                    lecBadge.className = histLectureBadgeClass(row.lecture_status);
                    lecBadge.style.fontSize = "11px";
                    lecBadge.style.padding = "1px 7px";
                    lecBadge.textContent = histLectureBadgeText(row.lecture_status);
                    subLine.appendChild(subStrong);
                    if (row.is_extra) {
                        const extraBadge = document.createElement("span");
                        extraBadge.className = "badge badge-approved";
                        extraBadge.style.fontSize = "11px";
                        extraBadge.style.padding = "1px 7px";
                        extraBadge.textContent = "Extra";
                        subLine.appendChild(extraBadge);
                    }
                    subLine.appendChild(lecBadge);

                    const metaLine = document.createElement("div");
                    metaLine.className = "muted";
                    metaLine.style.fontSize = "12px";
                    const timeSpan = document.createElement("span");
                    timeSpan.className = "mono";
                    timeSpan.textContent = formatTime12h(row.start_time || "") + "–" + formatTime12h(row.end_time || "");
                    metaLine.appendChild(timeSpan);
                    metaLine.appendChild(
                        document.createTextNode(
                            " · " + (row.class_name || "") + " (" + (row.division || "") + ") · " + (row.lecture_type || "Theory")
                        )
                    );
                    lecBox.appendChild(subLine);
                    lecBox.appendChild(metaLine);
                    tdLec.appendChild(lecBox);
                    tr.appendChild(tdLec);

                    // 3. Entry / Last Seen
                    const tdTime = document.createElement("td");
                    const timeBox = document.createElement("div");
                    timeBox.className = "history-time-cell";
                    const inSpan = document.createElement("span");
                    inSpan.className = row.entry_time ? "mono" : "muted";
                    inSpan.textContent = "In: " + (row.entry_time ? formatTime12h(row.entry_time) : "—");
                    const outSpan = document.createElement("span");
                    outSpan.className = row.last_seen_time ? "mono" : "muted";
                    outSpan.style.fontSize = "12px";
                    outSpan.textContent = "Last: " + (row.last_seen_time ? formatTime12h(row.last_seen_time) : "—");
                    timeBox.appendChild(inSpan);
                    timeBox.appendChild(outSpan);
                    tdTime.appendChild(timeBox);
                    tr.appendChild(tdTime);

                    // 4. Status & Source
                    const tdStat = document.createElement("td");
                    const statBox = document.createElement("div");
                    statBox.className = "history-status-cell";
                    const stBadge = document.createElement("span");
                    stBadge.className = histStatusBadgeClass(row.status);
                    stBadge.textContent = histStatusDisplay(row.status);
                    const srcSpan = document.createElement("span");
                    srcSpan.className = "muted";
                    srcSpan.style.fontSize = "11px";
                    srcSpan.textContent = (row.source || "Roster") + (row.review_note ? " · Note recorded" : "");
                    statBox.appendChild(stBadge);
                    statBox.appendChild(srcSpan);
                    tdStat.appendChild(statBox);
                    tr.appendChild(tdStat);

                    // 5. Action
                    const tdAct = document.createElement("td");
                    tdAct.style.textAlign = "right";
                    tdAct.style.whiteSpace = "nowrap";
                    const btn = document.createElement("button");
                    btn.type = "button";
                    btn.className = "btn btn-secondary btn-sm history-detail-btn";
                    btn.textContent = "Details";
                    btn.setAttribute("data-record", JSON.stringify(row));
                    tdAct.appendChild(btn);
                    tr.appendChild(tdAct);

                    tbody.appendChild(tr);
                });

                table.appendChild(tbody);
                wrap.appendChild(table);
                section.appendChild(wrap);
                stack.appendChild(section);
            });

            resultsContainer.appendChild(stack);

            if ((pag.total_pages || 1) > 1) {
                const nav = document.createElement("nav");
                nav.className = "history-pagination";
                nav.setAttribute("aria-label", "Attendance history pagination");

                const pageInfo = document.createElement("div");
                pageInfo.className = "muted";
                pageInfo.style.fontSize = "13px";
                pageInfo.appendChild(document.createTextNode("Page "));
                const sCur = document.createElement("strong");
                sCur.className = "mono";
                sCur.textContent = String(pag.page);
                pageInfo.appendChild(sCur);
                pageInfo.appendChild(document.createTextNode(" of "));
                const sAll = document.createElement("strong");
                sAll.className = "mono";
                sAll.textContent = String(pag.total_pages);
                pageInfo.appendChild(sAll);

                const btnGrp = document.createElement("div");
                btnGrp.className = "toolbar-group";

                const prevBtn = document.createElement("button");
                prevBtn.type = "button";
                prevBtn.className = "btn btn-secondary btn-sm";
                prevBtn.textContent = "← Previous";
                prevBtn.disabled = !pag.has_prev;
                if (pag.has_prev) {
                    prevBtn.addEventListener("click", function () {
                        fetchHistory(pag.page - 1);
                    });
                }

                const nextBtn = document.createElement("button");
                nextBtn.type = "button";
                nextBtn.className = "btn btn-secondary btn-sm";
                nextBtn.textContent = "Next →";
                nextBtn.disabled = !pag.has_next;
                if (pag.has_next) {
                    nextBtn.addEventListener("click", function () {
                        fetchHistory(pag.page + 1);
                    });
                }

                btnGrp.appendChild(prevBtn);
                btnGrp.appendChild(nextBtn);
                nav.appendChild(pageInfo);
                nav.appendChild(btnGrp);
                resultsContainer.appendChild(nav);
            }
        }

        async function fetchHistory(pageNum) {
            const clientErr = validateClientFilters();
            if (clientErr) {
                showValidationError(clientErr);
                return;
            }
            activePage = pageNum || 1;
            const params = buildHistoryParams(activePage);
            setLoading(true);
            showValidationError(null);

            try {
                const resp = await fetch("/api/history?" + params.toString(), {
                    headers: { Accept: "application/json" }
                });
                const data = await resp.json();
                if (!resp.ok || !data.ok) {
                    showValidationError(data.error || "Could not load attendance history.");
                    return;
                }
                updateSummaryCards(data.summary || {});
                updateActiveRangeBanner(data.filters || {});
                updateExportLinks(data.export_params || {});
                updateQuickChipHighlight(data.filters || {});
                renderHistoryResults(data);

                const cleanUrl = "/history?" + params.toString();
                if (window.history && window.history.replaceState) {
                    window.history.replaceState(null, "", cleanUrl);
                }
            } catch (err) {
                showValidationError("Network error while loading attendance history.");
            } finally {
                setLoading(false);
            }
        }

        function applyQuickPreset(preset) {
            if (!periodSel || !dateInput) return;
            if (preset === "today") {
                periodSel.value = "day";
                dateInput.value = todayStr;
            } else if (preset === "yesterday") {
                periodSel.value = "day";
                dateInput.value = yesterdayStr;
            } else if (preset === "week") {
                periodSel.value = "week";
                dateInput.value = todayStr;
            } else if (preset === "month") {
                periodSel.value = "month";
                dateInput.value = todayStr;
            }
            syncPeriodVisibility();
            fetchHistory(1);
        }

        function resetHistoryFilters(event) {
            if (event) event.preventDefault();
            if (periodSel) periodSel.value = "day";
            if (dateInput) dateInput.value = todayStr;
            if (dateFromInput) dateFromInput.value = todayStr;
            if (dateToInput) dateToInput.value = todayStr;
            if (statusSel) statusSel.value = "all";
            if (searchInput) searchInput.value = "";
            if (subjectSel) subjectSel.value = "";
            if (lectureSel) lectureSel.value = "";
            if (sortSel) sortSel.value = "date_desc";
            if (perPageSel) perPageSel.value = "25";
            syncPeriodVisibility();
            fetchHistory(1);
        }

        async function openHistoryDetailModal(record) {
            if (!detailModal || !detailBody || !record) return;
            if (detailTitle) {
                detailTitle.textContent = (record.student_name || "Student") + " — " + (record.subject || "Lecture");
            }
            if (detailSubtitle) {
                detailSubtitle.textContent =
                    (record.attendance_date || "") + " · " +
                    formatTime12h(record.start_time || "") + "–" + formatTime12h(record.end_time || "") + " · " +
                    (record.class_name || "") + " (" + (record.division || "") + ")";
            }

            detailBody.replaceChildren();

            const infoGrid = document.createElement("div");
            infoGrid.className = "info-list";
            const addInfo = function (lbl, val) {
                const box = document.createElement("div");
                box.className = "info-item";
                const l = document.createElement("div");
                l.className = "info-label";
                l.textContent = lbl;
                const v = document.createElement("div");
                v.className = "info-value";
                v.textContent = val || "—";
                box.appendChild(l);
                box.appendChild(v);
                infoGrid.appendChild(box);
            };
            addInfo("Attendance Status", histStatusDisplay(record.status));
            addInfo("Record Source", record.source || "Roster");
            addInfo("Roll Number", record.roll_number || "Not Assigned");
            addInfo("Lecture Status", histLectureBadgeText(record.lecture_status));
            addInfo("Entry Time", record.entry_time ? formatTime12h(record.entry_time) : "—");
            addInfo("Last Seen Time", record.last_seen_time ? formatTime12h(record.last_seen_time) : "—");
            detailBody.appendChild(infoGrid);

            if (record.review_note || record.teacher_note || record.lecture_status_reason) {
                const noteBox = document.createElement("div");
                noteBox.className = "alert alert-info";
                noteBox.style.marginBottom = "14px";
                const parts = [];
                if (record.review_note) parts.push("Review / Correction Reason: " + record.review_note);
                if (record.teacher_note) parts.push("Teacher Note: " + record.teacher_note);
                if (record.lecture_status_reason) parts.push("Lecture Note: " + record.lecture_status_reason);
                noteBox.textContent = parts.join(" | ");
                detailBody.appendChild(noteBox);
            }

            const linksBar = document.createElement("div");
            linksBar.className = "toolbar-group";
            linksBar.style.marginBottom = "16px";
            if (record.student_id) {
                const stuLink = document.createElement("a");
                stuLink.href = "/students/" + encodeURIComponent(String(record.student_id));
                stuLink.className = "btn btn-teal btn-sm";
                stuLink.textContent = "Open Student Profile & Full History";
                linksBar.appendChild(stuLink);
            }
            if (record.lecture_id) {
                const revLink = document.createElement("a");
                revLink.href = "/reviews?lecture_id=" + encodeURIComponent(String(record.lecture_id));
                revLink.className = "btn btn-secondary btn-sm";
                revLink.textContent = "Log Review / Exception";
                linksBar.appendChild(revLink);

                const dashLink = document.createElement("a");
                dashLink.href = "/?lecture_id=" + encodeURIComponent(String(record.lecture_id));
                dashLink.className = "btn btn-secondary btn-sm";
                dashLink.textContent = "Open Lecture on Dashboard";
                linksBar.appendChild(dashLink);
            }
            detailBody.appendChild(linksBar);

            const lecHeader = document.createElement("h3");
            lecHeader.className = "section-subtitle";
            lecHeader.textContent = "Full Lecture Roster Snapshot";
            detailBody.appendChild(lecHeader);

            const rosterHolder = document.createElement("div");
            rosterHolder.className = "muted";
            rosterHolder.textContent = "Loading lecture attendance breakdown...";
            detailBody.appendChild(rosterHolder);

            detailModal.hidden = false;

            if (record.lecture_id) {
                try {
                    const resp = await fetch("/api/lectures/" + encodeURIComponent(String(record.lecture_id)) + "/detail", {
                        headers: { Accept: "application/json" }
                    });
                    const data = await resp.json();
                    if (!resp.ok || !data.ok) {
                        rosterHolder.textContent = data.error || "Unable to load lecture breakdown.";
                        return;
                    }
                    const lSum = data.summary || {};
                    const lRecs = data.records || [];

                    const wrap = document.createElement("div");
                    const strip = document.createElement("div");
                    strip.className = "report-summary-bar";
                    strip.style.marginBottom = "10px";
                    strip.textContent =
                        "Roster: " + (lSum.total_students ?? 0) +
                        "   |   Present/Approved: " + (lSum.present ?? 0) +
                        "   |   Absent: " + (lSum.absent ?? 0) +
                        "   |   Pending: " + (lSum.pending ?? 0) +
                        "   |   Review: " + (lSum.needs_review ?? 0);
                    wrap.appendChild(strip);

                    const tw = document.createElement("div");
                    tw.className = "table-wrap";
                    const tbl = document.createElement("table");
                    tbl.className = "table";
                    const thd = document.createElement("thead");
                    const htr = document.createElement("tr");
                    ["Student", "Roll", "Entry", "Status", "Source"].forEach(function (t) {
                        const th = document.createElement("th");
                        th.textContent = t;
                        htr.appendChild(th);
                    });
                    thd.appendChild(htr);
                    tbl.appendChild(thd);

                    const tb = document.createElement("tbody");
                    lRecs.forEach(function (r) {
                        const tr = document.createElement("tr");
                        if (r.student_name === record.student_name) {
                            tr.style.backgroundColor = "#eef8f7";
                        }
                        const tdN = document.createElement("td");
                        const sn = document.createElement("strong");
                        sn.textContent = r.student_name || "";
                        tdN.appendChild(sn);

                        const tdR = document.createElement("td");
                        tdR.className = r.roll_number ? "mono" : "muted";
                        tdR.textContent = r.roll_number || "—";

                        const tdE = document.createElement("td");
                        tdE.className = r.entry_time ? "mono" : "muted";
                        tdE.textContent = r.entry_time ? formatTime12h(r.entry_time) : "—";

                        const tdS = document.createElement("td");
                        const b = document.createElement("span");
                        b.className = histStatusBadgeClass(r.status);
                        b.textContent = histStatusDisplay(r.status);
                        tdS.appendChild(b);

                        const tdSrc = document.createElement("td");
                        tdSrc.className = "muted";
                        tdSrc.textContent = r.source || "Roster";

                        tr.appendChild(tdN);
                        tr.appendChild(tdR);
                        tr.appendChild(tdE);
                        tr.appendChild(tdS);
                        tr.appendChild(tdSrc);
                        tb.appendChild(tr);
                    });
                    tbl.appendChild(tb);
                    tw.appendChild(tbl);
                    wrap.appendChild(tw);
                    rosterHolder.replaceWith(wrap);
                } catch (err) {
                    rosterHolder.textContent = "Network error loading lecture breakdown.";
                }
            } else {
                rosterHolder.textContent = "No lecture ID associated with this record.";
            }
        }

        function closeHistoryDetailModal() {
            if (detailModal) detailModal.hidden = true;
        }

        syncPeriodVisibility();

        if (periodSel) {
            periodSel.addEventListener("change", function () {
                syncPeriodVisibility();
            });
        }

        quickChips.forEach(function (chip) {
            chip.addEventListener("click", function () {
                applyQuickPreset(chip.getAttribute("data-quick-preset"));
            });
        });

        if (filterForm) {
            filterForm.addEventListener("submit", function (event) {
                event.preventDefault();
                fetchHistory(1);
            });
        }

        if (sortSel) {
            sortSel.addEventListener("change", function () {
                fetchHistory(1);
            });
        }

        if (perPageSel) {
            perPageSel.addEventListener("change", function () {
                fetchHistory(1);
            });
        }

        if (resetBtn) {
            resetBtn.addEventListener("click", resetHistoryFilters);
        }

        if (resultsContainer) {
            resultsContainer.addEventListener("click", function (event) {
                const detailBtn = event.target.closest(".history-detail-btn");
                if (detailBtn) {
                    try {
                        const rec = JSON.parse(detailBtn.getAttribute("data-record") || "{}");
                        openHistoryDetailModal(rec);
                    } catch (err) {}
                    return;
                }
                const pageLink = event.target.closest(".history-page-link");
                if (pageLink) {
                    event.preventDefault();
                    const targetPage = Number(pageLink.getAttribute("data-page")) || 1;
                    fetchHistory(targetPage);
                }
            });
        }

        if (closeDetailBtn) {
            closeDetailBtn.addEventListener("click", closeHistoryDetailModal);
        }
        if (detailModal) {
            detailModal.addEventListener("click", function (event) {
                if (event.target === detailModal) closeHistoryDetailModal();
            });
        }
        document.addEventListener("keydown", function (event) {
            if (event.key === "Escape" && detailModal && !detailModal.hidden) {
                closeHistoryDetailModal();
            }
        });
    }

    // Attendance Graphs & Analytics (Dedicated Graphs & Analytics Page)
    const analyticsRoot = document.getElementById("attendanceAnalyticsRoot");
    if (analyticsRoot && analyticsRoot.dataset.initialized !== "1") {
        analyticsRoot.dataset.initialized = "1";

        const SVG_NS = "http://www.w3.org/2000/svg";
        const apiUrl = analyticsRoot.getAttribute("data-api-url") || "";
        const filterForm = document.getElementById("analyticsPageFilterForm");
        const refreshBtn = document.getElementById("analyticsRefreshBtn");
        const loadingEl = document.getElementById("analyticsLoadingIndicator");
        const errorEl = document.getElementById("analyticsErrorAlert");
        const tooltipEl = document.getElementById("analyticsTooltip");
        const monthSelect = document.getElementById("analyticsMonthSelect");
        const studentSelect = document.getElementById("analyticsStudentSelect");
        const studentLoadingEl = document.getElementById("studentAnalyticsLoading");
        const studentErrorEl = document.getElementById("studentAnalyticsError");

        let currentAbort = null;
        let studentAbort = null;
        let currentPayload = null;
        let currentStudentPayload = null;

        try {
            const seedEl = document.getElementById("analyticsInitialData");
            currentPayload = seedEl && seedEl.textContent ? JSON.parse(seedEl.textContent) : null;
        } catch (err) {
            currentPayload = null;
        }
        try {
            const stuSeedEl = document.getElementById("analyticsInitialStudentData");
            currentStudentPayload = stuSeedEl && stuSeedEl.textContent ? JSON.parse(stuSeedEl.textContent) : null;
        } catch (err) {
            currentStudentPayload = null;
        }

        function el(tag, className, text) {
            const node = document.createElement(tag);
            if (className) node.className = className;
            if (text !== undefined && text !== null) node.textContent = String(text);
            return node;
        }

        function svgEl(tag, attrs) {
            const node = document.createElementNS(SVG_NS, tag);
            if (attrs) {
                Object.keys(attrs).forEach(function (k) {
                    node.setAttribute(k, String(attrs[k]));
                });
            }
            return node;
        }

        function showErrorBanner(msg) {
            if (!errorEl) return;
            if (!msg) {
                errorEl.textContent = "";
                errorEl.hidden = true;
            } else {
                errorEl.textContent = msg;
                errorEl.hidden = false;
            }
        }

        function showStudentError(msg) {
            if (!studentErrorEl) return;
            if (!msg) {
                studentErrorEl.textContent = "";
                studentErrorEl.hidden = true;
            } else {
                studentErrorEl.textContent = msg;
                studentErrorEl.hidden = false;
            }
        }

        function setAnalyticsLoading(isLoading) {
            if (loadingEl) loadingEl.hidden = !isLoading;
            if (refreshBtn) refreshBtn.disabled = isLoading;
        }

        function setStudentLoading(isLoading) {
            if (studentLoadingEl) studentLoadingEl.hidden = !isLoading;
            if (studentSelect) studentSelect.disabled = isLoading;
        }

        function hideTooltip() {
            if (tooltipEl) {
                tooltipEl.hidden = true;
                tooltipEl.textContent = "";
            }
        }

        function positionTooltip(targetEl) {
            if (!tooltipEl || !targetEl) return;
            const tipText = targetEl.getAttribute("data-tip");
            if (!tipText) {
                hideTooltip();
                return;
            }
            tooltipEl.textContent = tipText;
            tooltipEl.hidden = false;

            const rect = targetEl.getBoundingClientRect();
            const tw = tooltipEl.offsetWidth || 180;
            const th = tooltipEl.offsetHeight || 40;
            let left = rect.left + rect.width / 2 - tw / 2;
            let top = rect.top - th - 10;
            if (left < 8) left = 8;
            if (left + tw > window.innerWidth - 8) {
                left = Math.max(8, window.innerWidth - tw - 8);
            }
            if (top < 8) {
                top = rect.bottom + 10;
            }
            tooltipEl.style.left = Math.round(left) + "px";
            tooltipEl.style.top = Math.round(top) + "px";
        }

        function bindTooltipContainer(container) {
            if (!container) return;
            container.addEventListener("pointerover", function (evt) {
                const target = evt.target.closest("[data-tip]");
                if (target) positionTooltip(target);
            });
            container.addEventListener("pointerout", function (evt) {
                const target = evt.target.closest("[data-tip]");
                if (target && (!evt.relatedTarget || !target.contains(evt.relatedTarget))) {
                    hideTooltip();
                }
            });
            container.addEventListener("focusin", function (evt) {
                const target = evt.target.closest("[data-tip]");
                if (target) positionTooltip(target);
            });
            container.addEventListener("focusout", function () {
                hideTooltip();
            });
        }

        function getPresentAbsentPct(item) {
            if (!item) return { presentPct: null, absentPct: null };
            if (item.present_percentage !== null && item.present_percentage !== undefined &&
                item.absent_percentage !== null && item.absent_percentage !== undefined) {
                return {
                    presentPct: Number(item.present_percentage),
                    absentPct: Number(item.absent_percentage)
                };
            }
            const att = Number(item.attended ?? item.present ?? 0);
            const abs = Number(item.absent ?? 0);
            const confirmed = att + abs;
            if (confirmed <= 0) return { presentPct: null, absentPct: null };
            const p = Math.round((att / confirmed) * 1000) / 10;
            const a = Math.round((100 - p) * 10) / 10;
            return { presentPct: p, absentPct: a };
        }

        function renderEmptyState(host, title, message) {
            host.replaceChildren();
            const box = el("div", "chart-empty-state");
            box.appendChild(el("strong", "chart-empty-title", title || "No attendance data available."));
            if (message) {
                box.appendChild(el("p", "chart-empty-msg", message));
            }
            host.appendChild(box);
        }

        function renderSafe(hostId, metaId, fn, data) {
            const host = document.getElementById(hostId);
            if (!host) return;
            try {
                fn(host, document.getElementById(metaId), data);
            } catch (err) {
                host.replaceChildren();
                const errBox = el("div", "chart-empty-state chart-error-box");
                errBox.appendChild(el("strong", "chart-empty-title", "Unable to display chart."));
                errBox.appendChild(el("p", "chart-empty-msg", err && err.message ? err.message : "Unexpected data format."));
                host.appendChild(errBox);
            }
        }

        function appendLegend(host) {
            const legend = el("div", "chart-footnote");
            legend.appendChild(el("span", "legend-dot legend-teal"));
            legend.appendChild(document.createTextNode("Present %  "));
            legend.appendChild(el("span", "legend-dot legend-red"));
            legend.appendChild(document.createTextNode("Absent %"));
            host.appendChild(legend);
        }

        function createStackedProgress(presentPct, absentPct, tipText) {
            const track = el("div", "stack-track");
            if (tipText) {
                track.setAttribute("tabindex", "0");
                track.setAttribute("data-tip", tipText);
                track.setAttribute("aria-label", tipText);
            }
            const pFill = el("div", "stack-fill-present");
            pFill.style.width = Math.min(100, Math.max(0, presentPct)) + "%";
            const aFill = el("div", "stack-fill-absent");
            aFill.style.width = Math.min(100, Math.max(0, absentPct)) + "%";
            track.appendChild(pFill);
            track.appendChild(aFill);
            return track;
        }

        function updateSummaryStrip(data) {
            const sum = (data && data.summary) || {};
            const pcts = getPresentAbsentPct(sum);
            const setText = function (id, val) {
                const node = document.getElementById(id);
                if (node) node.textContent = String(val);
            };
            setText("anSumPresentPct", pcts.presentPct !== null ? pcts.presentPct + "%" : "—");
            setText("anSumAbsentPct", pcts.absentPct !== null ? pcts.absentPct + "%" : "—");
            setText("anSumPresentSub", (sum.attended ?? 0) + " present");
            setText("anSumAbsentSub", (sum.absent ?? 0) + " absent");

            const lecturesCount = Number(sum.conducted_lectures ?? 0);
            setText("anSumLectures", lecturesCount);
            setText("anSumLecturesSub", "completed lecture" + (lecturesCount === 1 ? "" : "s"));

            const sub = document.getElementById("analyticsSubtitle");
            if (sub && data) {
                sub.replaceChildren();
                sub.appendChild(document.createTextNode("Overall Present and Absent percentages across completed lectures"));
                if (data.filters && data.filters.subject) {
                    sub.appendChild(document.createTextNode(" · Subject: "));
                    sub.appendChild(el("strong", "", data.filters.subject));
                }
            }
        }

        // Shared grouped Present vs Absent bar chart (Monthly & Weekly)
        function renderPeriodBarChart(host, opts) {
            const items = Array.isArray(opts.items) ? opts.items : [];
            const validItems = items.filter(function (it) {
                const pcts = getPresentAbsentPct(it);
                return pcts.presentPct !== null && pcts.absentPct !== null;
            });

            if (validItems.length === 0) {
                renderEmptyState(host, opts.emptyTitle, opts.emptyMsg);
                return;
            }

            const compact = Boolean(opts.compact);
            const groupW = items.length > 6 ? 78 : 88;
            const pad = { top: 24, right: 16, bottom: 40, left: 42 };
            const W = Math.max(compact ? 420 : 500, pad.left + pad.right + items.length * groupW);
            const H = compact ? 196 : 228;
            const innerH = H - pad.top - pad.bottom;

            const scrollWrap = el("div", "chart-scroll-wrap");
            const svg = svgEl("svg", {
                viewBox: "0 0 " + W + " " + H,
                class: "analytics-svg",
                style: items.length > 6 ? "min-width:" + W + "px;" : "",
                role: "img",
                "aria-label": opts.ariaLabel || "Attendance Percentage Chart"
            });

            [0, 25, 50, 75, 100].forEach(function (tick) {
                const y = pad.top + innerH - (tick / 100) * innerH;
                svg.appendChild(svgEl("line", {
                    x1: pad.left, y1: y, x2: W - pad.right, y2: y,
                    class: "svg-grid-line"
                }));
                const lbl = svgEl("text", {
                    x: pad.left - 8, y: y + 4,
                    "text-anchor": "end",
                    class: "svg-axis-label"
                });
                lbl.textContent = tick + "%";
                svg.appendChild(lbl);
            });

            const availW = W - pad.left - pad.right;
            const stepW = availW / items.length;
            const barW = Math.min(24, Math.max(14, (stepW - 20) / 2));
            const pairGap = 4;
            const showBarValues = items.length <= 6;

            items.forEach(function (item, idx) {
                const cx = pad.left + idx * stepW + stepW / 2;
                const pcts = getPresentAbsentPct(item);

                if (pcts.presentPct !== null && pcts.absentPct !== null) {
                    const pVal = pcts.presentPct;
                    const aVal = pcts.absentPct;
                    const pHeight = pVal > 0 ? Math.max(3, (pVal / 100) * innerH) : 2;
                    const aHeight = aVal > 0 ? Math.max(3, (aVal / 100) * innerH) : 2;
                    const pX = cx - pairGap / 2 - barW;
                    const aX = cx + pairGap / 2;
                    const pY = pad.top + innerH - pHeight;
                    const aY = pad.top + innerH - aHeight;

                    const dateDetail = Array.isArray(item.lecture_dates) && item.lecture_dates.length
                        ? " · Lecture dates: " + item.lecture_dates.join(", ")
                        : "";
                    const tip = item.label + ": Present " + pVal + "% (" + (item.attended ?? 0) + "), Absent " +
                        aVal + "% (" + (item.absent ?? 0) + ")" + dateDetail;

                    svg.appendChild(svgEl("rect", {
                        x: pX, y: pY, width: barW, height: pHeight, rx: 4,
                        tabindex: "0",
                        class: "svg-bar svg-bar-ok",
                        "data-tip": tip
                    }));

                    svg.appendChild(svgEl("rect", {
                        x: aX, y: aY, width: barW, height: aHeight, rx: 4,
                        tabindex: "0",
                        class: "svg-bar svg-bar-alert",
                        "data-tip": tip
                    }));

                    if (showBarValues) {
                        const pLbl = svgEl("text", {
                            x: pX + barW / 2,
                            y: Math.max(12, pY - 5),
                            "text-anchor": "middle",
                            class: "svg-val-label svg-val-teal"
                        });
                        pLbl.textContent = pVal + "%";
                        svg.appendChild(pLbl);

                        const aLbl = svgEl("text", {
                            x: aX + barW / 2,
                            y: Math.max(12, aY - 5),
                            "text-anchor": "middle",
                            class: "svg-val-label svg-val-alert"
                        });
                        aLbl.textContent = aVal + "%";
                        svg.appendChild(aLbl);
                    }
                } else {
                    const gapY = pad.top + innerH - 6;
                    svg.appendChild(svgEl("rect", {
                        x: cx - 14, y: gapY, width: 28, height: 6, rx: 3,
                        tabindex: "0",
                        class: "svg-bar-stub",
                        "data-tip": item.label + ": No completed lectures"
                    }));
                }

                const xLbl = svgEl("text", {
                    x: cx,
                    y: H - 14,
                    "text-anchor": "middle",
                    class: "svg-axis-label"
                });
                xLbl.textContent = item.short_label || item.label;
                svg.appendChild(xLbl);
            });

            scrollWrap.appendChild(svg);
            host.replaceChildren(scrollWrap);
            appendLegend(host);
        }

        function syncMonthOptions(monthlyItems) {
            if (!monthSelect) return;
            const prevVal = monthSelect.value;
            monthSelect.replaceChildren();
            monthSelect.appendChild(el("option", "", "All Months")).value = "";
            monthlyItems.forEach(function (m) {
                const opt = el("option", "", m.label);
                opt.value = m.month;
                monthSelect.appendChild(opt);
            });
            if (prevVal && monthlyItems.some(function (m) { return m.month === prevVal; })) {
                monthSelect.value = prevVal;
            } else {
                monthSelect.value = "";
            }
        }

        // A. Monthly Attendance
        function renderMonthlyAttendance(host, metaEl, data) {
            const items = Array.isArray(data.monthly_trend) ? data.monthly_trend : [];
            syncMonthOptions(items);
            const selectedMonth = monthSelect ? monthSelect.value : "";

            if (selectedMonth) {
                const chosen = items.find(function (m) { return m.month === selectedMonth; });
                if (metaEl) metaEl.textContent = chosen ? chosen.label : selectedMonth;
                if (!chosen) {
                    renderEmptyState(host, "No data for selected month.", "Choose another month or select All Months.");
                    return;
                }
                const pcts = getPresentAbsentPct(chosen);
                if (pcts.presentPct === null || pcts.absentPct === null) {
                    renderEmptyState(
                        host,
                        "No completed lectures in " + chosen.label + ".",
                        "Select All Months or choose another month."
                    );
                    return;
                }

                const focusBox = el("div", "month-focus-card");
                const statRow = el("div", "month-focus-stats");

                const pStat = el("div", "focus-stat focus-stat-present");
                pStat.appendChild(el("span", "focus-stat-label", "Present"));
                pStat.appendChild(el("strong", "focus-stat-value teal mono", pcts.presentPct + "%"));
                pStat.appendChild(el("span", "focus-stat-sub", (chosen.attended ?? 0) + " present"));

                const aStat = el("div", "focus-stat focus-stat-absent");
                aStat.appendChild(el("span", "focus-stat-label", "Absent"));
                aStat.appendChild(el("strong", "focus-stat-value red mono", pcts.absentPct + "%"));
                aStat.appendChild(el("span", "focus-stat-sub", (chosen.absent ?? 0) + " absent"));

                statRow.appendChild(pStat);
                statRow.appendChild(aStat);
                focusBox.appendChild(statRow);

                const tip = chosen.label + ": Present " + pcts.presentPct + "%, Absent " + pcts.absentPct + "%";
                focusBox.appendChild(createStackedProgress(pcts.presentPct, pcts.absentPct, tip));
                focusBox.appendChild(el(
                    "div",
                    "focus-stat-meta",
                    chosen.conducted_lectures + " completed lecture" + (chosen.conducted_lectures === 1 ? "" : "s") +
                    " in " + chosen.label
                ));
                host.replaceChildren(focusBox);
                appendLegend(host);
                return;
            }

            const validCount = items.filter(function (m) { return getPresentAbsentPct(m).presentPct !== null; }).length;
            if (metaEl) {
                metaEl.textContent = validCount ? validCount + " month" + (validCount === 1 ? "" : "s") : "No data";
            }
            renderPeriodBarChart(host, {
                items: items,
                emptyTitle: "No monthly attendance data yet.",
                emptyMsg: "Monthly Present and Absent percentages appear after completed lectures.",
                ariaLabel: "Monthly Attendance Bar Chart"
            });
        }

        // B. Weekly Attendance
        function renderWeeklyAttendance(host, metaEl, data) {
            const items = Array.isArray(data.weekly_trend) ? data.weekly_trend : [];
            if (metaEl) {
                metaEl.textContent = items.length ? items.length + " week" + (items.length === 1 ? "" : "s") : "No data";
            }
            renderPeriodBarChart(host, {
                items: items,
                emptyTitle: "No weekly attendance data yet.",
                emptyMsg: "Weekly attendance appears for weeks that have completed lectures.",
                ariaLabel: "Weekly Attendance Bar Chart"
            });
        }

        // C. Subject-wise Attendance
        function renderSubjectAttendance(host, metaEl, data) {
            const items = Array.isArray(data.subject_wise) ? data.subject_wise : [];
            const assessed = items.filter(function (s) {
                return getPresentAbsentPct(s).presentPct !== null;
            });

            if (metaEl) {
                metaEl.textContent = assessed.length
                    ? assessed.length + " subject" + (assessed.length === 1 ? "" : "s")
                    : "No data";
            }

            if (items.length === 0) {
                renderEmptyState(
                    host,
                    "No subject attendance data yet.",
                    "Subject percentages appear once lectures are completed for the selected filters."
                );
                return;
            }

            const list = el("div", "subject-bar-list");
            items.forEach(function (sub) {
                const pcts = getPresentAbsentPct(sub);
                const row = el("div", "subject-bar-row");
                const head = el("div", "subject-bar-head");
                head.appendChild(el("strong", "subject-bar-name", sub.subject));

                const metrics = el("div", "subject-bar-metrics");
                if (pcts.presentPct !== null && pcts.absentPct !== null) {
                    metrics.appendChild(el("span", "subject-pct-present mono", "Present " + pcts.presentPct + "%"));
                    metrics.appendChild(el("span", "subject-pct-sep", "·"));
                    metrics.appendChild(el("span", "subject-pct-absent mono", "Absent " + pcts.absentPct + "%"));
                    metrics.appendChild(el("span", "subject-count-muted mono", "(" + (sub.attended ?? 0) + "/" + ((sub.attended ?? 0) + (sub.absent ?? 0)) + ")"));
                } else {
                    metrics.appendChild(el("span", "subject-pct-muted", "No completed lectures"));
                }
                head.appendChild(metrics);
                row.appendChild(head);

                if (pcts.presentPct !== null && pcts.absentPct !== null) {
                    const tip = sub.subject + ": Present " + pcts.presentPct + "% (" + (sub.attended ?? 0) +
                        "), Absent " + pcts.absentPct + "% (" + (sub.absent ?? 0) + ")";
                    row.appendChild(createStackedProgress(pcts.presentPct, pcts.absentPct, tip));
                } else {
                    const emptyTrack = el("div", "stack-track stack-track-empty");
                    emptyTrack.setAttribute("tabindex", "0");
                    emptyTrack.setAttribute("data-tip", sub.subject + ": No completed lectures yet");
                    row.appendChild(emptyTrack);
                }

                list.appendChild(row);
            });

            host.replaceChildren(list);
            appendLegend(host);
        }

        // D. Student-wise Attendance
        function renderStudentAttendance(host, studentData) {
            const selectedId = studentSelect ? studentSelect.value : "";
            if (!selectedId) {
                renderEmptyState(
                    host,
                    "Select a student",
                    "Choose a student above to view their overall Present and Absent percentages and monthly trend."
                );
                return;
            }

            if (!studentData || !studentData.student) {
                renderEmptyState(
                    host,
                    "No student attendance loaded.",
                    "Try selecting the student again or adjusting your filters."
                );
                return;
            }

            const stu = studentData.student;
            const sum = studentData.summary || {};
            const pcts = getPresentAbsentPct(sum);
            const container = el("div", "student-analytics-panel");

            const header = el("div", "student-summary-head");
            const identity = el("div", "student-identity");
            identity.appendChild(el("strong", "student-name-title", stu.student_name));
            const subLine = [
                stu.roll_number ? "Roll " + stu.roll_number : "",
                stu.class_name ? stu.class_name + (stu.division ? " (" + stu.division + ")" : "") : ""
            ].filter(Boolean).join(" · ");
            if (subLine) {
                identity.appendChild(el("span", "student-identity-meta", subLine));
            }
            header.appendChild(identity);
            header.appendChild(el(
                "span",
                "chart-meta-pill",
                (sum.conducted_lectures ?? 0) + " lecture" + ((sum.conducted_lectures ?? 0) === 1 ? "" : "s")
            ));
            container.appendChild(header);

            if (pcts.presentPct === null || pcts.absentPct === null) {
                const emptyWrap = el("div");
                renderEmptyState(
                    emptyWrap,
                    "No completed lectures for " + stu.student_name + ".",
                    "No attendance records were found for this student in the selected period."
                );
                container.appendChild(emptyWrap);
                host.replaceChildren(container);
                return;
            }

            const statRow = el("div", "month-focus-stats");
            const pStat = el("div", "focus-stat focus-stat-present");
            pStat.appendChild(el("span", "focus-stat-label", "Present"));
            pStat.appendChild(el("strong", "focus-stat-value teal mono", pcts.presentPct + "%"));
            pStat.appendChild(el("span", "focus-stat-sub", (sum.attended ?? 0) + " present"));

            const aStat = el("div", "focus-stat focus-stat-absent");
            aStat.appendChild(el("span", "focus-stat-label", "Absent"));
            aStat.appendChild(el("strong", "focus-stat-value red mono", pcts.absentPct + "%"));
            aStat.appendChild(el("span", "focus-stat-sub", (sum.absent ?? 0) + " absent"));

            statRow.appendChild(pStat);
            statRow.appendChild(aStat);
            container.appendChild(statRow);

            const tip = stu.student_name + ": Present " + pcts.presentPct + "%, Absent " + pcts.absentPct + "%";
            container.appendChild(createStackedProgress(pcts.presentPct, pcts.absentPct, tip));

            const trendHead = el("div", "student-trend-title", "Monthly Attendance Trend");
            container.appendChild(trendHead);

            const trendHost = el("div", "student-trend-host");
            trendHost.id = "chartStudentMonthlyTrend";
            renderPeriodBarChart(trendHost, {
                items: Array.isArray(studentData.monthly_trend) ? studentData.monthly_trend : [],
                emptyTitle: "No monthly trend data.",
                emptyMsg: "Monthly breakdown appears once completed lectures exist for this student.",
                ariaLabel: "Student Monthly Attendance Trend",
                compact: true
            });
            container.appendChild(trendHost);
            host.replaceChildren(container);
        }

        function renderAllCharts(data) {
            if (!data) return;
            hideTooltip();
            updateSummaryStrip(data);
            renderSafe("chartMonthlyAttendance", "metaMonthlyAttendance", renderMonthlyAttendance, data);
            renderSafe("chartWeeklyAttendance", "metaWeeklyAttendance", renderWeeklyAttendance, data);
            renderSafe("chartSubjectAttendance", "metaSubjectAttendance", renderSubjectAttendance, data);
        }

        function collectFilterParams() {
            const params = new URLSearchParams();
            if (filterForm) {
                const fd = new FormData(filterForm);
                fd.forEach(function (val, key) {
                    const clean = String(val || "").trim();
                    if (clean !== "") {
                        params.set(key, clean);
                    }
                });
            }
            return params;
        }

        async function loadStudentAnalytics(studentId) {
            const host = document.getElementById("chartStudentAttendance");
            if (!host) return;
            showStudentError("");

            if (!studentId) {
                currentStudentPayload = null;
                renderStudentAttendance(host, null);
                return;
            }
            if (!apiUrl) return;

            const params = collectFilterParams();
            params.set("student_id", String(studentId));
            const df = params.get("date_from") || "";
            const dt = params.get("date_to") || "";
            if (df && dt && dt < df) {
                showStudentError("'To' date must be on or after 'From' date.");
                return;
            }

            if (studentAbort) {
                studentAbort.abort();
            }
            studentAbort = new AbortController();
            setStudentLoading(true);
            try {
                const resp = await fetch(apiUrl + "?" + params.toString(), {
                    headers: { Accept: "application/json" },
                    signal: studentAbort.signal
                });
                if (resp.status === 401) {
                    window.location.href = "/login";
                    return;
                }
                const payload = await resp.json();
                if (!resp.ok || payload.ok === false) {
                    showStudentError(payload.error || "Unable to load student attendance data.");
                    return;
                }
                currentStudentPayload = payload;
                renderStudentAttendance(host, payload);
            } catch (err) {
                if (err && err.name === "AbortError") return;
                showStudentError("Network error while loading student attendance.");
            } finally {
                setStudentLoading(false);
            }
        }

        async function refreshAnalytics() {
            if (!apiUrl) return;
            const params = collectFilterParams();
            const df = params.get("date_from") || "";
            const dt = params.get("date_to") || "";
            if (df && dt && dt < df) {
                showErrorBanner("'To' date must be on or after 'From' date.");
                return;
            }

            if (currentAbort) {
                currentAbort.abort();
            }
            currentAbort = new AbortController();

            showErrorBanner("");
            setAnalyticsLoading(true);
            try {
                const qs = params.toString();
                const resp = await fetch(qs ? apiUrl + "?" + qs : apiUrl, {
                    headers: { Accept: "application/json" },
                    signal: currentAbort.signal
                });
                if (resp.status === 401) {
                    window.location.href = "/login";
                    return;
                }
                const payload = await resp.json();
                if (!resp.ok || payload.ok === false) {
                    showErrorBanner(payload.error || "Unable to load analytics data for these filters.");
                    return;
                }
                currentPayload = payload;
                renderAllCharts(payload);

                if (studentSelect && studentSelect.value) {
                    loadStudentAnalytics(studentSelect.value);
                }
            } catch (err) {
                if (err && err.name === "AbortError") return;
                showErrorBanner("Network error while refreshing attendance graphs.");
            } finally {
                setAnalyticsLoading(false);
            }
        }

        [
            "chartMonthlyAttendance",
            "chartWeeklyAttendance",
            "chartSubjectAttendance",
            "chartStudentAttendance"
        ].forEach(function (id) {
            bindTooltipContainer(document.getElementById(id));
        });

        window.addEventListener("scroll", hideTooltip, { passive: true });
        document.addEventListener("keydown", function (evt) {
            if (evt.key === "Escape") hideTooltip();
        });

        if (refreshBtn) {
            refreshBtn.addEventListener("click", function () {
                refreshAnalytics();
            });
        }

        if (monthSelect) {
            monthSelect.addEventListener("change", function () {
                if (currentPayload) {
                    renderSafe("chartMonthlyAttendance", "metaMonthlyAttendance", renderMonthlyAttendance, currentPayload);
                }
            });
        }

        if (studentSelect) {
            studentSelect.addEventListener("change", function () {
                loadStudentAnalytics(studentSelect.value);
            });
        }

        if (filterForm) {
            filterForm.addEventListener("submit", function (evt) {
                evt.preventDefault();
                refreshAnalytics();
            });
            filterForm.querySelectorAll("select, input[type='date']").forEach(function (ctrl) {
                ctrl.addEventListener("change", function () {
                    refreshAnalytics();
                });
            });
        }

        if (currentPayload) {
            renderAllCharts(currentPayload);
        } else {
            refreshAnalytics();
        }

        const studentHost = document.getElementById("chartStudentAttendance");
        if (studentHost) {
            if (studentSelect && studentSelect.value) {
                if (currentStudentPayload && currentStudentPayload.student &&
                    String(currentStudentPayload.student.id) === String(studentSelect.value)) {
                    renderStudentAttendance(studentHost, currentStudentPayload);
                } else {
                    loadStudentAnalytics(studentSelect.value);
                }
            } else {
                renderStudentAttendance(studentHost, null);
            }
        }
    }

    // Accessible three-dot (⋮) action menus (Settings & secondary actions)
    const actionMenus = document.querySelectorAll("[data-action-menu]");
    if (actionMenus.length > 0) {
        function closeAllActionMenus(exceptMenu) {
            actionMenus.forEach(function (menu) {
                if (menu === exceptMenu) return;
                const trigger = menu.querySelector("[data-menu-trigger]");
                const dropdown = menu.querySelector("[data-menu-dropdown]");
                if (dropdown) dropdown.hidden = true;
                if (trigger) trigger.setAttribute("aria-expanded", "false");
            });
        }

        actionMenus.forEach(function (menu) {
            const trigger = menu.querySelector("[data-menu-trigger]");
            const dropdown = menu.querySelector("[data-menu-dropdown]");
            if (!trigger || !dropdown) return;

            trigger.addEventListener("click", function (evt) {
                evt.stopPropagation();
                const willOpen = dropdown.hidden;
                closeAllActionMenus(menu);
                dropdown.hidden = !willOpen;
                trigger.setAttribute("aria-expanded", String(willOpen));
                if (willOpen) {
                    const firstItem = dropdown.querySelector("[role='menuitem']");
                    if (firstItem) firstItem.focus();
                }
            });

            dropdown.addEventListener("click", function (evt) {
                if (evt.target.closest("[role='menuitem']")) {
                    dropdown.hidden = true;
                    trigger.setAttribute("aria-expanded", "false");
                }
            });

            dropdown.addEventListener("keydown", function (evt) {
                const items = Array.from(dropdown.querySelectorAll("[role='menuitem']"));
                if (!items.length) return;
                const idx = items.indexOf(document.activeElement);
                if (evt.key === "ArrowDown") {
                    evt.preventDefault();
                    items[(idx + 1) % items.length].focus();
                } else if (evt.key === "ArrowUp") {
                    evt.preventDefault();
                    items[(idx - 1 + items.length) % items.length].focus();
                } else if (evt.key === "Escape") {
                    evt.preventDefault();
                    dropdown.hidden = true;
                    trigger.setAttribute("aria-expanded", "false");
                    trigger.focus();
                }
            });
        });

        document.addEventListener("click", function (evt) {
            if (!evt.target.closest("[data-action-menu]")) {
                closeAllActionMenus(null);
            }
        });

        document.addEventListener("keydown", function (evt) {
            if (evt.key === "Escape") {
                closeAllActionMenus(null);
            }
        });
    }
})();
