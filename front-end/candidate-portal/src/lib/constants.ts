import type { TFunction } from 'i18next';
import dreamJob from '@assets/dream-job.jpg';
import buildCareer from '@assets/build-career.jpg';
import growConfidence from '@assets/grow-confidence.jpg';

export const LandingPageContent = (t: TFunction) => [
  {
    image: dreamJob,
    title: t('landing.dreamJob'),
    description: t('landing.dreamJobDescription'),
  },
  {
    image: buildCareer,
    title: t('landing.buildCareer'),
    description: t('landing.buildCareerDescription'),
  },
  {
    image: growConfidence,
    title: t('landing.growConfidence'),
    description: t('landing.growConfidenceDescription'),
  },
];
