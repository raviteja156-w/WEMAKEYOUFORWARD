// Colours, fonts and radii of JOBFLEX. After any change here, or a new class in templates/ or static/js/, rebuild
// static/css/tailwind.css (docs/FRONTEND_ASSETS.md). Write class names in full: 'text-' + colour is not found.
module.exports = {
  content: { relative: true, files: ['../../templates/**/*.html', '../../static/js/*.js'] },
  theme: {
    extend: {
      colors: {
        navy: '#0B1230',
        'navy-soft': '#141B3F',
        'navy-elevated': '#1B234D',
        ink: '#12142B',
        cream: '#F8F6F1',
        'cream-dim': '#EFEBE2',
        indigo: { DEFAULT: '#6C5CF5', dark: '#5342D6' },
        mint: { DEFAULT: '#2BE0BE', soft: '#E2F7F2' },
        amber: '#FFB74A',
        rose: '#FF6B87',
        sky: { DEFAULT: '#3B82F6' },
        grey: { DEFAULT: '#8B8F9E', line: '#E4E1D9' }
      },
      fontFamily: {
        sans: ['Inter', 'sans-serif'],
        display: ['Plus Jakarta Sans', 'sans-serif']
      },
      borderRadius: { '2xl': '18px', '3xl': '22px' }
    }
  }
};
