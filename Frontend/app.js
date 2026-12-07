const form = document.getElementById("transcode-form");
  const input = document.getElementById("video-url");
  const captureDurationField = document.getElementById("capture-duration-field");
  const captureDurationInput = document.getElementById("capture-duration");
  const button = form.querySelector('button[type="submit"]');
  const result = document.getElementById("result");
  const progressBar = document.getElementById("progress-bar");
  const player = document.getElementById("hls-player");
  const recentJobsBody = document.getElementById("recent-jobs-body");
  const videoLibraryList = document.getElementById("video-library-list");
  const processingView = document.getElementById("processing-view");
  const videoLibraryView = document.getElementById("video-library");
  const navLinks = document.querySelectorAll(".nav-link");
  let hlsInstance = null;

  function isLiveSource() {
    const source = input.value.trim().toLowerCase();
    return source.startsWith("udp://") || source.startsWith("srt://");
  }

  function updateCaptureDurationField() {
    const liveSource = isLiveSource();
    captureDurationField.hidden = !liveSource;
    captureDurationInput.required = liveSource;
    if (!liveSource) {
      captureDurationInput.value = "";
    }
  }

  navLinks.forEach((link) => {
  link.addEventListener("click", (event) => {
    event.preventDefault();

    const showVideos = link.getAttribute("href") === "#video-library";
    processingView.hidden = showVideos;
    videoLibraryView.hidden = !showVideos;

    navLinks.forEach((item) => {
      const isActive = item === link;
      item.classList.toggle("active", isActive);

      if (isActive) {
        item.setAttribute("aria-current", "page");
      } else {
        item.removeAttribute("aria-current");
      }
    });
  });
});

  function loadHls(playlistUrl) {
  if (hlsInstance) {
    hlsInstance.destroy();
    hlsInstance = null;
  }

  player.pause();
  player.removeAttribute("src");
  player.load();

  if (player.canPlayType("application/vnd.apple.mpegurl")) {
    player.src = playlistUrl;
    return;
  }

  if (typeof Hls !== "undefined" && Hls.isSupported()) {
    hlsInstance = new Hls();
    hlsInstance.loadSource(playlistUrl);
    hlsInstance.attachMedia(player);
    return;
  }

  result.textContent = "Este navegador no admite reproducción HLS.";
}
function renderVideoLibrary(videos) {
  videoLibraryList.replaceChildren();

  if (videos.length === 0) {
    videoLibraryList.textContent = "Todavía no hay videos HLS disponibles.";
    return;
  }

  for (const video of videos) {
    const item = document.createElement("div");
    const title = document.createElement("p");
    const playButton = document.createElement("button");

    title.textContent = `Video ${video.job_id}`;
    playButton.type = "button";
    playButton.textContent = "Cargar para reproducir";
    playButton.addEventListener("click", () => {
      loadHls(video.playlist_url);
      result.textContent = `Cargado: ${video.job_id}. Usa los controles del reproductor.`;
    });

    item.append(title, playButton);
    videoLibraryList.appendChild(item);
  }
}

async function loadStoredVideos() {
  try {
    const response = await fetch("/videos");
    const videos = await response.json();

    if (!response.ok) {
      throw new Error(videos.detail || `Error HTTP ${response.status}`);
    }

    renderVideoLibrary(videos);
  } catch (error) {
    videoLibraryList.textContent =
      `No se pudo cargar la biblioteca: ${error.message}`;
    console.error(error);
  }
}

  function renderRecentJobs(jobs) {
  recentJobsBody.replaceChildren();

  if (jobs.length === 0) {
    const row = document.createElement("tr");
    const cell = document.createElement("td");
    cell.colSpan = 4;
    cell.textContent = "Todavía no hay trabajos recientes.";
    row.appendChild(cell);
    recentJobsBody.appendChild(row);
    return;
  }

  const statusLabels = {
    queued: "En cola",
    processing: "Procesando",
    completed: "Completado / subido",
    failed: "Fallido / incompleto",
  };

  for (const job of jobs) {
    const row = document.createElement("tr");
    const videoCell = document.createElement("td");
    const statusCell = document.createElement("td");
    const progressCell = document.createElement("td");
    const dateCell = document.createElement("td");

    videoCell.textContent = job.video_url;
    videoCell.title = job.video_url;
    statusCell.textContent = statusLabels[job.status] || job.status;
    statusCell.dataset.status = job.status;
    progressCell.textContent = `${job.progress}%`;
    dateCell.textContent = new Date(job.created_at).toLocaleString("es");

    row.append(videoCell, statusCell, progressCell, dateCell);
    recentJobsBody.appendChild(row);
  }
}

async function refreshRecentJobs() {
  try {
    const response = await fetch("/jobs");
    const jobs = await response.json();

    if (!response.ok) {
      throw new Error(jobs.detail || `Error HTTP ${response.status}`);
    }

    renderRecentJobs(jobs);
  } catch (error) {
    const row = document.createElement("tr");
    const cell = document.createElement("td");
    cell.colSpan = 4;
    cell.textContent = `No se pudo cargar el historial: ${error.message}`;
    row.appendChild(cell);
    recentJobsBody.replaceChildren(row);
    console.error(error);
  }
}

  async function watchJob(jobId) {
    while (true) {
      const response = await fetch(`/jobs/${encodeURIComponent(jobId)}`);
      const job = await response.json();

      if (!response.ok) {
        throw new Error(job.detail || `Error HTTP ${response.status}`);
      }

      result.textContent =
        `Trabajo ${job.job_id}: ${job.status} (${job.progress}%)`;
      progressBar.value = job.progress;
      await refreshRecentJobs();

      if (job.status === "completed") {
        if (!job.playlist_url) {
          throw new Error("El trabajo terminó sin una URL de playlist.");
        }
        loadHls(job.playlist_url);
        await loadStoredVideos();
        return;
      }

      if (job.status === "failed") {
        return;
      }

      await new Promise((resolve) => setTimeout(resolve, 2000));
    }
  }
  refreshRecentJobs();
  loadStoredVideos();
  input.addEventListener("input", updateCaptureDurationField);
  updateCaptureDurationField();
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    button.disabled = true;
    result.textContent = "Enviando trabajo...";

    try {
      const requestBody = { video_url: input.value.trim() };
      if (isLiveSource()) {
        requestBody.capture_duration_minutes = Number(captureDurationInput.value);
      }

      const response = await fetch("/transcode", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(requestBody)
      });
      const data = await response.json();

      if (!response.ok) {
        const detail = Array.isArray(data.detail)
          ? data.detail.map((error) => error.msg).join(", ")
          : data.detail;
        throw new Error(detail || `Error HTTP ${response.status}`);
      }

      await watchJob(data.job_id);
    } catch (error) {
      result.textContent = `Error: ${error.message}`;
    } finally {
      button.disabled = false;
    }
  });