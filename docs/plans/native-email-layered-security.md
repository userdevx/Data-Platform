# DataWorc — Native Layered Email Security

## Objective

Replace Stalwart with independently maintained DataWorc
email infrastructure and layered security.

Reuse the existing Data Engine, Account Engine, Security
Engine, Communication Engine and local Intelligence Runtime.

No competing system of record or cloud inference dependency
is introduced.

## Phase 1 — Sender authentication

- Native SPF evaluation.
- Production dependency integration.
- Native SMTP authentication integration.
- Persistent authentication evidence.
- Native DKIM signing, verification and key management.
- Native DMARC evaluation and aggregate reporting.
- Authorized sender and domain inventory.
- Verified DMARC reject policy deployment.

## Phase 2 — Unified security policy

- Inbound and outbound security enforcement.
- Rate limits and abuse prevention.
- Quarantine and controlled release.
- Deterministic security decisions.
- Security auditing and evidence persistence.

## Phase 3 — Threat detection

- Spam and malware detection.
- Phishing detection.
- Business email compromise detection.
- Behavioral and correspondence analysis.
- Domain and executive impersonation detection.
- Suspicious payment-change detection.
- Malicious URL and attachment inspection.
- QR-code phishing detection.
- False-positive and false-negative measurement.

## Phase 4 — Identity and device protection

- FIDO2 and WebAuthn passkeys.
- Phishing-resistant multifactor authentication.
- Managed and trusted-device policies.
- Session monitoring and revocation.
- Account takeover detection and recovery.

## Phase 5 — Data protection

- Transport and storage encryption.
- Data classification.
- Inbound and outbound data loss prevention.
- Sensitive-content and attachment inspection.
- Recipient authorization policies.
- Archiving and retention.
- Access control and controlled deletion.

## Phase 6 — Human security

- Role-based awareness training.
- Authorized phishing simulations.
- Security reporting workflows.
- One-click reporting, subject to interface authorization.

## Phase 7 — Incident response and recovery

- Incident classification and response playbooks.
- Account containment and investigation.
- Encrypted independent backups.
- Restoration testing and disaster recovery exercises.

## Phase 8 — Governance and verification

- Applicable NIST and CIS control mapping.
- Applicable regulatory and compliance mapping.
- Dependency licensing and vulnerability governance.
- Authorized sender inventory verification.
- Authentication and detection effectiveness metrics.
- Security incident and response metrics.
- Executive and board-level reporting.
- Real integration and security regression testing.
- Performance and operational resilience verification.

## Phase 9 — Production deployment and Stalwart retirement

- Complete required native mail protocols.
- Verify mailbox and account migration.
- Verify public mail delivery and reception.
- Verify security policy enforcement and recovery.
- Retire Stalwart only after acceptance criteria pass.

## Data Engine requirements

Security evidence must use the existing record contract:

source, category, data_type, value, unit

The Data Engine remains authoritative.

## Current checkpoint

Previous verified commit: 7daf4ae.

Active component: Native SPF evaluator.

Evaluator verification alone does not establish operational
SMTP integration or production security enforcement.

SPF completion requires real inbound SMTP evaluation and
persistent authentication evidence before advancing to DKIM.
