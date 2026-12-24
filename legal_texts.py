"""The original wording of the Privacy Policy and Terms of Service, used until the admin changes it.

Plain text: an empty line starts a new paragraph, "- " a list point, **bold**, *italic*, {words} are filled in by
site_content.py."""

PRIVACY_SUBTITLE = 'Last updated: 14 November 2026 · Compliant with the Privacy Act 1988 (Cth) and Australian Privacy Principles (APPs)'

PRIVACY_SECTIONS = [
    ('1. Commitment to Privacy',
     '{company} (ACN {acn}) ("JOBFLEX", "we", "our", "us") is dedicated to safeguarding the personal '
     'information of our users, employers, and job seekers. We are bound by the *Privacy Act 1988 '
     '(Cth)* and the Australian Privacy Principles (APPs), which regulate how we collect, store, '
     'use, and disclose personal and sensitive information.'),
    ('2. Information We Collect',
     'We collect information strictly necessary to provide talent matching, application tracking, '
     'and employment marketplace services:\n\n'
     '- **Job Seekers:** Full name, email address, contact telephone, geographical location, work '
     'rights status, career headline, resumes/CVs (including parsed work history, education '
     'credentials, and technical competencies), and profile preferences.\n'
     '- **Employers:** Organization name, registered entity name, business registration number (e.g. '
     'ABN, EIN, GSTIN), company address, contact person details, billing records, and posted job '
     'descriptions.\n'
     '- **Technical Information:** IP addresses, browser user-agent, session identifiers, and '
     'aggregated analytical telemetry to ensure security and prevent platform abuse.'),
    ('3. Purpose and Use of Information',
     'Your information is processed for the following operational purposes:\n\n'
     '- Facilitating job applications between candidates and hiring organizations.\n'
     '- Delivering AI-assisted resume ATS scoring and interview preparation roadmaps.\n'
     '- Verifying employer legitimacy and ABN registrations with the Australian Business Register '
     '(ABR).\n'
     '- Communicating critical service updates, application status transitions, and authentication '
     'notices.\n'
     '- Preventing fraudulent listings, unauthorized platform access, and security breaches.\n\n'
     '**We do not sell, rent, or trade your personal information to third-party data brokers or '
     'advertisers.**'),
    ('4. Disclosure to Employers',
     'When a job seeker submits an application or enables their profile for employer discovery, '
     'authorized hiring representatives of the target company receive access to the submitted '
     'resume, cover note, and relevant profile attributes. Employers are bound by applicable '
     'employment privacy standards and must not use candidate details for purposes outside candidate '
     'evaluation.'),
    ('5. Data Security & Storage',
     'All data in transit is encrypted using Transport Layer Security (TLS 1.3). Data at rest is '
     'safeguarded using AES-256 encryption within enterprise-grade PostgreSQL/Supabase '
     'infrastructure. Authentication sessions are secured with cryptographically signed tokens and '
     'HTTP-only, secure cookies. While no internet transmission is 100% infallible, we employ '
     'multi-tier defense controls to prevent unauthorized access or disclosure.'),
    ('6. Access and Correction Rights (APP 12 & 13)',
     'Under the APPs, you have the right to request access to the personal data we hold about you '
     'and to request corrections if you believe it is inaccurate or incomplete. You may update your '
     'profile or delete your account at any time via your user portal or by contacting our Privacy '
     'Officer.'),
    ('7. Privacy Officer Contact',
     'For inquiries, access requests, or complaints regarding our privacy compliance, please direct '
     'correspondence to:\n\n'
     '**JOBFLEX Privacy Officer**\n\n'
     'Email: {support_email}'),
]

TERMS_SUBTITLE = 'Effective: 14 November 2026 · Governing law: New South Wales, Australia'

TERMS_SECTIONS = [
    ('1. Acceptance of Terms',
     'By registering, browsing, posting, or applying through JOBFLEX ("the Platform"), you agree to '
     'be bound by these Terms of Service and our Privacy Policy. If you do not agree to these terms, '
     'you must refrain from using the Platform.'),
    ('2. Employer Obligations & Fair Work Compliance',
     'Employers posting vacancies on JOBFLEX warrant and agree that:\n\n'
     '- All job postings represent genuine, currently open employment or contracting opportunities.\n'
     '- Remuneration and employment conditions comply strictly with the *Fair Work Act 2009 (Cth)*, '
     'relevant Modern Awards, National Minimum Wage standards, and superannuation guarantee '
     'mandates.\n'
     '- Postings do not violate the *Sex Discrimination Act 1984*, *Racial Discrimination Act 1975*, '
     '*Disability Discrimination Act 1992*, or *Age Discrimination Act 2004*.\n'
     '- The company holds a valid, active business registration in its country (e.g. ABN, EIN, '
     'GSTIN, Company No.).\n\n'
     'JOBFLEX reserves the right to immediately suspend or remove any job ad or employer account '
     'that violates applicable fair employment laws without refund.'),
    ('3. Job Seeker Accounts & Representations',
     'Job seekers warrant that all credentials, employment histories, and certifications submitted '
     'in profiles, resumes, and applications are accurate and truthful. Any deceptive '
     'representations may result in immediate account termination.'),
    ('4. Commercial Packages, Payments & Subscriptions',
     'Each job post is charged a flat fee per job (A${job_price} AUD), every time a job is posted; '
     'bulk uploads are charged per job, inclusive of applicable taxes (e.g. GST/VAT). Payment '
     'processing is handled via certified PCI-DSS compliant gateways (e.g. Stripe). Job postings '
     'become live only upon successful payment confirmation. A job post stays live for {job_days} '
     'from publication date unless renewed.'),
    ('5. Intellectual Property & License',
     'JOBFLEX retains all intellectual property rights in the platform design, software code, '
     'algorithms, and brand assets. Users grant JOBFLEX a limited, non-exclusive license to host and '
     'display submitted job listings, company logos, and candidate profiles for the purpose of '
     'operating the talent platform.'),
    ('6. Limitation of Liability',
     'To the maximum extent permitted by the *Competition and Consumer Act 2010 (Cth)*, JOBFLEX does '
     'not guarantee that candidate applications will result in employment or that posted roles will '
     'be filled. JOBFLEX shall not be liable for indirect, incidental, or consequential damages '
     'resulting from platform use.'),
    ('7. Governing Law & Jurisdiction',
     'These terms are governed by the laws of the State of New South Wales, Australia. Any disputes '
     'arising out of these terms shall be subject to the exclusive jurisdiction of the courts of New '
     'South Wales.'),
]
