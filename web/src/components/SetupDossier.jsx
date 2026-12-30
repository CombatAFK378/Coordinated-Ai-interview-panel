import { agentHue } from "../lib/agents";
import { pct, prettyKey } from "../lib/format";

export default function SetupDossier({
  jd, setJd, resume, setResume, jdMeta, setJdMeta, resumeMeta, setResumeMeta,
  uploading, uploadPdf, parsing, previewDossier, dossier, joined, nameOf,
  candidatePhone, setCandidatePhone, where, setWhere, meetLink, setMeetLink,
  autoStart, setAutoStart,
}) {
  return (
    <div className="setup">
      <div className="setup-head">
        <strong>Interview dossier</strong>
        <p className="setup-sub">
          Upload the job description and the candidate's resume as PDFs, or paste the text.
          The panel, the competency weights and the questions all adapt to the role.
          Leave both blank for a generic panel.
        </p>
      </div>

      <div className="setup-cols">
        <div className="setup-col">
          <label className="filebtn">
            <input type="file" accept="application/pdf,.pdf"
                   onChange={(e) => uploadPdf("jd", e.target)}
                   disabled={joined || uploading === "jd"} />
            <i className="ph ph-paperclip" aria-hidden="true" />
            {uploading === "jd"
              ? "Reading"
              : jdMeta
              ? `${jdMeta.filename}, ${jdMeta.pages}p`
              : "Upload job description"}
          </label>
          <textarea
            className="setup-ta"
            placeholder="or paste the job description here"
            value={jd}
            onChange={(e) => { setJd(e.target.value); setJdMeta(null); }}
            disabled={joined}
            aria-label="Job description"
          />
        </div>

        <div className="setup-col">
          <label className="filebtn">
            <input type="file" accept="application/pdf,.pdf"
                   onChange={(e) => uploadPdf("resume", e.target)}
                   disabled={joined || uploading === "resume"} />
            <i className="ph ph-paperclip" aria-hidden="true" />
            {uploading === "resume"
              ? "Reading"
              : resumeMeta
              ? `${resumeMeta.filename}, ${resumeMeta.pages}p`
              : "Upload resume"}
          </label>
          <textarea
            className="setup-ta"
            placeholder="or paste the candidate resume here"
            value={resume}
            onChange={(e) => { setResume(e.target.value); setResumeMeta(null); }}
            disabled={joined}
            aria-label="Candidate resume"
          />
        </div>
      </div>

      <div className="setup-phone">
        <label className="sec-label" htmlFor="candidate-phone">
          WhatsApp number (optional)
        </label>
        <input
          id="candidate-phone"
          className="setup-input"
          type="tel"
          inputMode="tel"
          autoComplete="off"
          placeholder="+91 98765 43210"
          value={candidatePhone}
          onChange={(e) => setCandidatePhone(e.target.value)}
          disabled={joined}
        />
        <p className="setup-sub">
          Add your number to get feedback on your interview performance on WhatsApp.
        </p>
      </div>

      <div className="setup-where">
        <span className="sec-label" id="where-label">Where the interview happens</span>
        <div className="where-opts" role="radiogroup" aria-labelledby="where-label">
          {[["browser", "ph-browser", "This browser"],
            ["meet", "ph-video-camera", "Google Meet"]].map(([id, icon, label]) => (
            <button key={id} type="button" role="radio" aria-checked={where === id}
                    className={"where-opt" + (where === id ? " on" : "")}
                    onClick={() => setWhere(id)} disabled={joined}>
              <i className={"ph " + icon} aria-hidden="true" />
              {label}
            </button>
          ))}
        </div>
        {where === "meet" && (
          <>
            <input
              className="setup-input setup-link"
              type="url"
              autoComplete="off"
              placeholder="https://meet.google.com/abc-defg-hij"
              value={meetLink}
              onChange={(e) => setMeetLink(e.target.value)}
              disabled={joined}
              aria-label="Google Meet link"
            />
            <label className="setup-check">
              <input type="checkbox" checked={autoStart} disabled={joined}
                     onChange={(e) => setAutoStart(e.target.checked)} />
              Start the interview as soon as the panel is let in
            </label>
            <p className="setup-sub">
              {autoStart
                ? "Admit the panel only after the candidate has joined, because Julian starts talking right away. "
                : "You'll press Start interview here once the candidate has joined. "}
              Send the candidate the same link. The panel hears the whole call as one voice,
              so only the candidate should talk once the interview starts. For the coding round, Liam
              asks them to share their screen in the Meet.
            </p>
          </>
        )}
      </div>

      <div className="setup-actions">
        <button onClick={previewDossier} disabled={parsing || (!jd.trim() && !resume.trim())}>
          <i className="ph ph-scan" aria-hidden="true" />
          {parsing ? "Reading" : "Preview dossier"}
        </button>
      </div>

      {dossier && (
        <div className="dossier">
          <div className="dossier-role">
            {dossier.seniority} {dossier.role}
            {dossier.candidate_name && (
              <span className="dossier-sum"> / candidate: {dossier.candidate_name}</span>
            )}
          </div>
          {dossier.summary && <p className="setup-sub">{dossier.summary}</p>}

          {(dossier.focus || []).length > 0 && (
            <div className="dossier-block">
              <span className="sec-label">Role focus</span>
              <div className="pillrow">
                {dossier.focus.map((f, i) => <span className="pill" key={i}>{f}</span>)}
              </div>
            </div>
          )}

          <div className="dossier-block">
            <span className="sec-label">Panel for this role</span>
            <div className="pillrow">
              {(dossier.panel || []).map((a) => (
                <span className="pill" key={a} style={{ "--hue": agentHue(a) }}>
                  <span className="pill-dot" />
                  {nameOf(a)}
                </span>
              ))}
            </div>
          </div>

          {Object.keys(dossier.competency_weights || {}).length > 0 && (
            <div className="dossier-block">
              <span className="sec-label">Competency weights</span>
              <div className="pillrow">
                {Object.entries(dossier.competency_weights).map(([k, v]) => (
                  <span className="pill pill-w" key={k}>
                    {prettyKey(k)} <b>{pct(v)}%</b>
                  </span>
                ))}
              </div>
            </div>
          )}

          {/* Per-interviewer rubric: what STRONG means for this specific role.
              The dossier has always returned this and it was never displayed. */}
          {Object.keys(dossier.rubrics || {}).length > 0 && (
            <div className="dossier-block">
              <span className="sec-label">What each interviewer is looking for</span>
              <div className="rubric-list">
                {Object.entries(dossier.rubrics).map(([id, text]) => (
                  <div className="rubric" key={id} style={{ "--hue": agentHue(id) }}>
                    <span className="rubric-who">
                      <span className="pill-dot" />
                      {nameOf(id)}
                    </span>
                    <span className="rubric-text">{text}</span>
                  </div>
                ))}
              </div>
            </div>
          )}

          {(dossier.resume_claims || []).length > 0 && (
            <div className="dossier-block">
              <span className="sec-label">
                Resume claims the panel will test ({dossier.resume_claims.length})
              </span>
              <div className="claimcheck">
                {dossier.resume_claims.slice(0, 8).map((c, i) => (
                  <div className="claimcheck-row" key={i}>
                    <b>{c.text}</b> <i>{c.competency}</i>
                  </div>
                ))}
              </div>
            </div>
          )}
        </div>
      )}
    </div>
  );
}
