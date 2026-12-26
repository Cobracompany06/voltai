// Hosted deployment serves the frontend and API from one origin, so use relative API paths.
// For local two-process testing (frontend on port 5500), point to the local FastAPI server.
window.NEXUS_CONFIG = {
  API_BASE_URL: (window.location.port === "5500" || window.location.protocol === "file:")
    ? "http://127.0.0.1:8000"
    : ""
};
