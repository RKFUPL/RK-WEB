import {defineConfig} from '@playwright/test';
import base from './playwright.search.config';
export default defineConfig({...base, testMatch:['colour-management.spec.ts','search.spec.ts','product-detail.spec.ts'], outputDir:process.env.RK_REFINEMENT_OUTPUT || 'test-results-refinements'});
