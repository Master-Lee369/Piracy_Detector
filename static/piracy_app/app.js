// static/piracy_app/app.js
function renderJson(obj) {
    return `<pre>${JSON.stringify(obj, null, 2)}</pre>`;
}

function verdictBadge(verdict) {
    return `<span class="badge ${verdict}">${verdict}</span>`;
}

async function postForm(form, url) {
    const formData = new FormData(form);
    const response = await fetch(url, {
        method: "POST",
        body: formData,
        headers: { "X-Requested-With": "XMLHttpRequest" }
    });

    const data = await response.json();
    if (!response.ok) {
        throw data;
    }
    return data;
}

async function getJson(url) {
    const response = await fetch(url, { headers: { "X-Requested-With": "XMLHttpRequest" } });
    return await response.json();
}

async function pollScan(scanId) {
    const resultBox = document.getElementById("scan-result");
    const messageBox = document.getElementById("scan-message");

    let attempts = 0;
    while (attempts < 60) {
        const data = await getJson(`/api/scans/${scanId}/`);
        if (data.status === "ready" || data.status === "failed") {
            if (data.status === "failed") {
                resultBox.innerHTML = renderJson(data);
                return;
            }

            let html = `
                <p><strong>Verdict:</strong> ${verdictBadge(data.verdict)}</p>
                <p><strong>Top score:</strong> ${data.top_score}%</p>
                <p><strong>Top matched original:</strong> ${data.top_asset || "-"}</p>
            `;

            if (data.message) {
                html += `<p class="muted">${data.message}</p>`;
            }

            if (data.matches && data.matches.length) {
                html += `<h4>Top matches</h4><ul>`;
                for (const match of data.matches) {
                    html += `
                        <li style="margin-bottom:14px;">
                            <strong>${match.title}</strong> by ${match.owner}<br>
                            Verdict: ${verdictBadge(match.verdict)}<br>
                            Score: ${match.score}%<br>
                            ${match.ml_probability !== null ? `ML confidence: ${match.ml_probability}%<br>` : ""}
                            ${renderJson(match.features)}
                        </li>
                    `;
                }
                html += `</ul>`;
            } else {
                html += `<p>No candidates found.</p>`;
            }

            resultBox.innerHTML = html;
            messageBox.textContent = "Scan completed.";
            return;
        }

        attempts += 1;
        messageBox.textContent = `Processing scan #${scanId}...`;
        await new Promise(resolve => setTimeout(resolve, 2000));
    }

    messageBox.textContent = "Timed out while waiting for the scan result.";
}

document.addEventListener("DOMContentLoaded", () => {
    const ownerForm = document.getElementById("owner-upload-form");
    const scanForm = document.getElementById("scan-form");

    if (ownerForm) {
        ownerForm.addEventListener("submit", async (event) => {
            event.preventDefault();
            const messageBox = document.getElementById("owner-upload-message");
            try {
                const data = await postForm(ownerForm, "/api/originals/upload/");
                messageBox.textContent = `${data.message} Detected modality: ${data.modality}.`;
                ownerForm.reset();
            } catch (error) {
                messageBox.textContent = error.error || "Upload failed.";
            }
        });
    }

    if (scanForm) {
        scanForm.addEventListener("submit", async (event) => {
            event.preventDefault();
            const messageBox = document.getElementById("scan-message");
            const resultBox = document.getElementById("scan-result");
            resultBox.innerHTML = "<p class='muted'>Submitting scan...</p>";

            try {
                const data = await postForm(scanForm, "/api/scans/upload/");
                messageBox.textContent = `${data.message} Detected modality: ${data.modality}.`;
                scanForm.reset();
                await pollScan(data.scan_id);
            } catch (error) {
                messageBox.textContent = error.error || "Scan submission failed.";
                resultBox.innerHTML = renderJson(error);
            }
        });
    }
});
