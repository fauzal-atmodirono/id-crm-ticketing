<script>
import { mapGetters } from 'vuex';
import { useAlert } from 'dashboard/composables';
import inboxMixin from 'shared/mixins/inboxMixin';
import SettingsToggleSection from 'dashboard/components-next/Settings/SettingsToggleSection.vue';
import SettingsFieldSection from 'dashboard/components-next/Settings/SettingsFieldSection.vue';
import WootMessageEditor from 'dashboard/components/widgets/WootWriter/Editor.vue';
import BusinessDay from './BusinessDay.vue';
import {
  timeSlotParse,
  timeSlotTransform,
  defaultTimeSlot,
  timeZoneOptions,
} from '../helpers/businessHour';
import NextButton from 'dashboard/components-next/button/Button.vue';
import ComboBox from 'dashboard/components-next/combobox/ComboBox.vue';
import { getInboxTiming, setInboxTiming } from 'dashboard/api/protonKnowledge';

const DEFAULT_TIMEZONE = {
  label: 'Pacific Time (US & Canada) (GMT-07:00)',
  value: 'America/Los_Angeles',
};

// Proton: per-inbox conversation-lifecycle idle timers (stored in the Proton
// backend, saved together with business hours by the single Update button).
// Empty field = inherit the global default.
const INACTIVITY_FIELDS = [
  { key: 'idle_warn_minutes', label: 'Warn after idle (min)', placeholder: '10' },
  {
    key: 'idle_close_grace_minutes',
    label: 'Close grace — in business hours (min)',
    placeholder: '5',
  },
  {
    key: 'idle_close_out_of_hours_grace_minutes',
    label: 'Close grace — out of hours (min)',
    placeholder: '0',
  },
  {
    key: 'confirm_grace_minutes',
    label: 'Resolution-confirm grace (min)',
    placeholder: '10',
  },
];

export default {
  components: {
    SettingsToggleSection,
    SettingsFieldSection,
    BusinessDay,
    NextButton,
    WootMessageEditor,
    ComboBox,
  },
  mixins: [inboxMixin],
  props: {
    inbox: {
      type: Object,
      default: () => ({}),
    },
  },
  data() {
    return {
      isBusinessHoursEnabled: false,
      unavailableMessage: '',
      timeZone: DEFAULT_TIMEZONE,
      dayNames: {
        0: 'Sunday',
        1: 'Monday',
        2: 'Tuesday',
        3: 'Wednesday',
        4: 'Thursday',
        5: 'Friday',
        6: 'Saturday',
      },
      timeSlots: [...defaultTimeSlot],
      inactivityFields: INACTIVITY_FIELDS,
      inactivityEnabled: true,
      idleWarningMessage: '',
      idleCloseMessage: '',
      resolutionPromptMessage: '',
      assignAgentMessage: '',
      surveyAiMessage: '',
      surveyAgentMessage: '',
      thanksMessage: '',
      timing: {
        idle_warn_minutes: null,
        idle_close_grace_minutes: null,
        idle_close_out_of_hours_grace_minutes: null,
        confirm_grace_minutes: null,
      },
    };
  },
  computed: {
    ...mapGetters({ uiFlags: 'inboxes/getUIFlags' }),
    hasError() {
      if (!this.isBusinessHoursEnabled) return false;
      return this.timeSlots.filter(slot => slot.from && !slot.valid).length > 0;
    },
    timeZones() {
      return [...timeZoneOptions()];
    },
    timeZoneValue: {
      get() {
        return this.timeZone.value;
      },
      set(value) {
        const match = this.timeZones.find(tz => tz.value === value);
        if (match) this.timeZone = match;
      },
    },
    isRichEditorEnabled() {
      if (
        this.isATwilioChannel ||
        this.isATwitterInbox ||
        this.isAFacebookInbox
      )
        return false;
      return true;
    },
  },
  watch: {
    inbox() {
      this.setDefaults();
    },
  },
  mounted() {
    this.setDefaults();
  },
  methods: {
    setDefaults() {
      const {
        working_hours_enabled: isEnabled = false,
        out_of_office_message: unavailableMessage,
        working_hours: timeSlots = [],
        timezone: timeZone,
      } = this.inbox;
      const slots = timeSlotParse(timeSlots).length
        ? timeSlotParse(timeSlots)
        : defaultTimeSlot;
      this.isBusinessHoursEnabled = isEnabled;
      this.unavailableMessage = unavailableMessage || '';
      this.timeSlots = slots;
      this.timeZone =
        this.timeZones.find(item => timeZone === item.value) ||
        DEFAULT_TIMEZONE;
      this.loadTiming();
    },
    async loadTiming() {
      if (!this.inbox || !this.inbox.id) return;
      try {
        const t = await getInboxTiming(this.inbox.id);
        if (t) {
          this.timing = {
            idle_warn_minutes: t.idle_warn_minutes ?? null,
            idle_close_grace_minutes: t.idle_close_grace_minutes ?? null,
            idle_close_out_of_hours_grace_minutes:
              t.idle_close_out_of_hours_grace_minutes ?? null,
            confirm_grace_minutes: t.confirm_grace_minutes ?? null,
          };
          this.inactivityEnabled = t.inactivity_enabled ?? true;
          this.idleWarningMessage = t.idle_warning_message ?? '';
          this.idleCloseMessage = t.idle_close_message ?? '';
          this.resolutionPromptMessage = t.resolution_prompt_message ?? '';
          this.assignAgentMessage = t.assign_agent_message ?? '';
          this.surveyAiMessage = t.survey_ai_message ?? '';
          this.surveyAgentMessage = t.survey_agent_message ?? '';
          this.thanksMessage = t.thanks_message ?? '';
        }
      } catch (error) {
        // fail-open: keep inherit (null) defaults if the fetch fails
      }
    },
    normalizeTiming(value) {
      if (value === '' || value === null || value === undefined) return null;
      const n = Number(value);
      if (Number.isNaN(n)) return null;
      return Math.max(0, Math.min(1440, Math.round(n)));
    },
    onSlotUpdate(slotIndex, slotData) {
      this.timeSlots = this.timeSlots.map(item =>
        item.day === slotIndex ? slotData : item
      );
    },
    async updateInbox() {
      try {
        const payload = {
          id: this.inbox.id,
          formData: false,
          working_hours_enabled: this.isBusinessHoursEnabled,
          out_of_office_message: this.unavailableMessage,
          working_hours: timeSlotTransform(this.timeSlots),
          timezone: this.timeZone.value,
          channel: {},
        };
        await this.$store.dispatch('inboxes/updateInbox', payload);
        // Proton: save the per-inbox inactivity timers to the Proton backend as
        // part of the same "Update" action (empty field -> null -> inherit).
        await setInboxTiming(this.inbox.id, {
          idle_warn_minutes: this.normalizeTiming(this.timing.idle_warn_minutes),
          idle_close_grace_minutes: this.normalizeTiming(
            this.timing.idle_close_grace_minutes
          ),
          idle_close_out_of_hours_grace_minutes: this.normalizeTiming(
            this.timing.idle_close_out_of_hours_grace_minutes
          ),
          confirm_grace_minutes: this.normalizeTiming(
            this.timing.confirm_grace_minutes
          ),
          idle_warning_message: this.idleWarningMessage.trim() || null,
          idle_close_message: this.idleCloseMessage.trim() || null,
          resolution_prompt_message: this.resolutionPromptMessage.trim() || null,
          assign_agent_message: this.assignAgentMessage.trim() || null,
          survey_ai_message: this.surveyAiMessage.trim() || null,
          survey_agent_message: this.surveyAgentMessage.trim() || null,
          thanks_message: this.thanksMessage.trim() || null,
          inactivity_enabled: this.inactivityEnabled,
        });
        useAlert(this.$t('INBOX_MGMT.EDIT.API.SUCCESS_MESSAGE'));
      } catch (error) {
        useAlert(error.message || this.$t('INBOX_MGMT.EDIT.API.ERROR_MESSAGE'));
      }
    },
  },
};
</script>

<template>
  <div class="mx-6">
    <SettingsToggleSection
      v-model="isBusinessHoursEnabled"
      :header="$t('INBOX_MGMT.BUSINESS_HOURS.TOGGLE_AVAILABILITY')"
      :description="$t('INBOX_MGMT.BUSINESS_HOURS.TOGGLE_HELP')"
    >
      <template v-if="isBusinessHoursEnabled" #editor>
        <div class="mb-4">
          <WootMessageEditor
            v-if="isRichEditorEnabled"
            v-model="unavailableMessage"
            enable-variables
            is-format-mode
            :placeholder="
              $t('INBOX_MGMT.BUSINESS_HOURS.UNAVAILABLE_MESSAGE_LABEL')
            "
            :min-height="4"
          />
          <textarea v-else v-model="unavailableMessage" type="text" />
        </div>
      </template>
    </SettingsToggleSection>

    <div v-if="isBusinessHoursEnabled" class="flex items-center my-8 py-1">
      <div class="flex-1 h-px bg-n-weak" />
      <span class="text-body-main text-n-slate-11 px-2">
        {{ $t('INBOX_MGMT.BUSINESS_HOURS.WEEKLY_TITLE') }}
      </span>
      <div class="flex-1 h-px bg-n-weak" />
    </div>

    <SettingsFieldSection
      v-if="isBusinessHoursEnabled"
      :label="$t('INBOX_MGMT.BUSINESS_HOURS.TIMEZONE_LABEL')"
    >
      <ComboBox
        v-model="timeZoneValue"
        :options="timeZones"
        :placeholder="$t('INBOX_MGMT.BUSINESS_HOURS.DAY.CHOOSE')"
        class="[&>div>button]:!bg-n-alpha-black2"
      />
    </SettingsFieldSection>

    <form class="flex flex-col" @submit.prevent="updateInbox">
      <div v-if="isBusinessHoursEnabled" class="mt-2">
        <div class="w-full">
          <table
            class="min-w-full table-auto outline outline-1 -outline-offset-1 outline-n-weak rounded-xl"
          >
            <thead>
              <tr class="border-b border-n-weak">
                <th
                  class="py-3 ltr:pl-4 ltr:pr-3 rtl:pl-3 rtl:pr-4 text-start text-heading-3 text-n-slate-12"
                >
                  {{ $t('INBOX_MGMT.BUSINESS_HOURS.DAY.DAY') }}
                </th>
                <th
                  class="py-3 ltr:pr-3 rtl:pl-3 text-start text-heading-3 text-n-slate-12"
                >
                  {{ $t('INBOX_MGMT.BUSINESS_HOURS.DAY.AVAILABILITY') }}
                </th>
                <th
                  class="py-3 ltr:pr-3 rtl:pl-3 text-start text-heading-3 text-n-slate-12"
                >
                  {{ $t('INBOX_MGMT.BUSINESS_HOURS.DAY.HOURS') }}
                </th>
              </tr>
            </thead>
            <tbody class="divide-y divide-n-weak">
              <BusinessDay
                v-for="timeSlot in timeSlots"
                :key="timeSlot.day"
                :day-name="dayNames[timeSlot.day]"
                :time-slot="timeSlot"
                @update="data => onSlotUpdate(timeSlot.day, data)"
              />
            </tbody>
          </table>
        </div>
      </div>
      <div class="mt-6">
        <div class="flex items-center my-4 py-1">
          <div class="flex-1 h-px bg-n-weak" />
          <span class="text-body-main text-n-slate-11 px-2">
            Inactivity &amp; auto-close
          </span>
          <div class="flex-1 h-px bg-n-weak" />
        </div>
        <SettingsToggleSection
          v-model="inactivityEnabled"
          header="Enable inactivity &amp; auto-close for this inbox"
          description="Warn the customer after N idle minutes, then auto-close after the grace period. Turn off to disable idle warnings and auto-close for this inbox."
        />
        <div class="mt-4">
          <label class="block mb-1 text-sm font-medium text-n-slate-12">
            Idle warning message
          </label>
          <textarea
            v-model="idleWarningMessage"
            rows="2"
            placeholder="Your chat will close in {{minutes}} minutes if we do not hear from you."
            class="w-full px-3 py-2 text-sm border rounded-lg border-n-weak bg-n-alpha-black2 text-n-slate-12 focus:outline-none"
          />
          <p class="mt-1 text-xs text-n-slate-11">
            Use <code v-pre>{{minutes}}</code> for the close-grace value. Leave empty to use the default.
          </p>
        </div>
        <div class="mt-4">
          <label class="block mb-1 text-sm font-medium text-n-slate-12">Chat closed message</label>
          <textarea v-model="idleCloseMessage" rows="2"
            placeholder="Closed due to inactivity."
            class="w-full px-3 py-2 text-sm border rounded-lg border-n-weak bg-n-alpha-black2 text-n-slate-12 focus:outline-none" />
        </div>
        <div class="mt-4">
          <label class="block mb-1 text-sm font-medium text-n-slate-12">Resolution prompt</label>
          <textarea v-model="resolutionPromptMessage" rows="2"
            placeholder="Is your case resolved? Please reply YES or NO."
            class="w-full px-3 py-2 text-sm border rounded-lg border-n-weak bg-n-alpha-black2 text-n-slate-12 focus:outline-none" />
        </div>
        <div class="mt-4">
          <label class="block mb-1 text-sm font-medium text-n-slate-12">Assign-to-agent message</label>
          <textarea v-model="assignAgentMessage" rows="2"
            placeholder="Thank you. We will assign an agent to assist you further."
            class="w-full px-3 py-2 text-sm border rounded-lg border-n-weak bg-n-alpha-black2 text-n-slate-12 focus:outline-none" />
        </div>
        <div class="mt-4">
          <label class="block mb-1 text-sm font-medium text-n-slate-12">AI rating survey</label>
          <textarea v-model="surveyAiMessage" rows="2"
            placeholder="Thank you. Please rate our AI assistant from 1 to 5."
            class="w-full px-3 py-2 text-sm border rounded-lg border-n-weak bg-n-alpha-black2 text-n-slate-12 focus:outline-none" />
        </div>
        <div class="mt-4">
          <label class="block mb-1 text-sm font-medium text-n-slate-12">Agent rating survey</label>
          <textarea v-model="surveyAgentMessage" rows="2"
            placeholder="Thank you. Please rate our support agent from 1 to 5."
            class="w-full px-3 py-2 text-sm border rounded-lg border-n-weak bg-n-alpha-black2 text-n-slate-12 focus:outline-none" />
        </div>
        <div class="mt-4">
          <label class="block mb-1 text-sm font-medium text-n-slate-12">Thank-you message</label>
          <textarea v-model="thanksMessage" rows="2"
            placeholder="Thank you for your feedback!"
            class="w-full px-3 py-2 text-sm border rounded-lg border-n-weak bg-n-alpha-black2 text-n-slate-12 focus:outline-none" />
        </div>
        <!-- existing v-for number inputs stay below, unchanged -->
        <div v-for="f in inactivityFields" :key="f.key" class="mb-4">
          <label class="block mb-1 text-sm font-medium text-n-slate-12">
            {{ f.label }}
          </label>
          <input
            v-model="timing[f.key]"
            type="number"
            min="0"
            max="1440"
            step="1"
            :placeholder="f.placeholder"
            class="w-full px-3 py-2 text-sm border rounded-lg border-n-weak bg-n-alpha-black2 text-n-slate-12 focus:outline-none"
          />
        </div>
      </div>

      <div class="w-full flex justify-end items-center py-4 mt-2">
        <NextButton
          type="submit"
          :label="$t('INBOX_MGMT.BUSINESS_HOURS.UPDATE')"
          :is-loading="uiFlags.isUpdating"
          :disabled="hasError"
        />
      </div>
    </form>
  </div>
</template>

<style lang="scss" scoped>
:deep(.message-editor) {
  @apply border-0;
}

textarea {
  @apply min-h-[4rem] mt-1.5;
}
</style>
