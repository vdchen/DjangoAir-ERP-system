<template>
  <div class="row g-4 mt-1">
    <!-- Crew & Pilot Scheduling -->
    <div class="col-lg-6">
      <div class="da-card p-4 h-100">
        <div class="d-flex justify-content-between align-items-center mb-3">
          <h3 class="h6 fw-bold mb-0">Crew &amp; Pilot Scheduling</h3>
          <span class="badge text-bg-light border text-dark">{{ crew.length }} Active Crew</span>
        </div>

        <div v-if="crewError" class="alert alert-danger py-2 small">{{ crewError }}</div>
        <div v-if="crewNotice" class="alert alert-success py-2 small">{{ crewNotice }}</div>

        <form class="row g-2 mb-3" @submit.prevent="assignCrew">
          <div class="col-md-5">
            <select v-model="selectedFlightId" class="form-select form-select-sm" @change="loadFlightCrew">
              <option v-for="f in flights" :key="f.id" :value="f.id">
                {{ f.flight_number }} ({{ f.origin.code }} &rarr; {{ f.destination.code }})
              </option>
            </select>
          </div>
          <div class="col-md-4">
            <select v-model="selectedCrewId" class="form-select form-select-sm">
              <option v-for="c in crew" :key="c.id" :value="c.id">
                {{ c.employee_code }} - {{ c.full_name }} ({{ c.role }})
              </option>
            </select>
          </div>
          <div class="col-md-3">
            <button type="submit" class="btn da-btn-primary btn-sm w-100" :disabled="!selectedFlightId || !selectedCrewId">
              Assign
            </button>
          </div>
        </form>

        <div v-if="flightCrew" class="small">
          <div class="d-flex justify-content-between align-items-center mb-2">
            <span class="fw-semibold">Roster for {{ flightCrew.flight_number }}</span>
            <span
              class="badge"
              :class="flightCrew.readiness.ready ? 'text-bg-success' : 'text-bg-warning text-dark'"
            >
              {{ flightCrew.readiness.ready ? "Flight Deck Ready" : "Understaffed" }}
            </span>
          </div>
          <ul v-if="flightCrew.assignments.length" class="list-group list-group-flush">
            <li
              v-for="a in flightCrew.assignments"
              :key="a.id"
              class="list-group-item px-0 py-1 d-flex justify-content-between align-items-center"
            >
              <span>
                <strong>{{ a.crew_member.employee_code }}</strong> {{ a.crew_member.full_name }}
                <span class="badge text-bg-light border text-dark ms-1">{{ a.assigned_role }}</span>
              </span>
              <button
                type="button"
                class="btn btn-link btn-sm text-danger p-0 text-decoration-none"
                @click="removeAssignment(a.id)"
              >
                Remove
              </button>
            </li>
          </ul>
          <div v-else class="text-muted">No crew assigned to this flight yet.</div>
        </div>
      </div>
    </div>

    <!-- Aircraft Maintenance & Grounded-Fleet Control -->
    <div class="col-lg-6">
      <div class="da-card p-4 h-100">
        <div class="d-flex justify-content-between align-items-center mb-3">
          <h3 class="h6 fw-bold mb-0">Aircraft Maintenance &amp; Airworthiness</h3>
          <span class="badge text-bg-light border text-dark">{{ maintenanceLogs.length }} Logs</span>
        </div>

        <div v-if="maintError" class="alert alert-danger py-2 small">{{ maintError }}</div>
        <div v-if="maintNotice" class="alert alert-success py-2 small">{{ maintNotice }}</div>

        <form class="row g-2 mb-3" @submit.prevent="logMaintenance">
          <div class="col-md-4">
            <select v-model="maintForm.airplane_id" class="form-select form-select-sm" required>
              <option v-for="p in airplanes" :key="p.id" :value="p.id">
                {{ p.registration_number }} ({{ p.operational_status }})
              </option>
            </select>
          </div>
          <div class="col-md-4">
            <select v-model="maintForm.severity" class="form-select form-select-sm">
              <option value="ROUTINE">Routine</option>
              <option value="MAJOR">Major</option>
              <option value="AOG_CRITICAL">AOG Critical (Grounds)</option>
            </select>
          </div>
          <div class="col-md-4">
            <select v-model="maintForm.check_type" class="form-select form-select-sm">
              <option value="A_CHECK">A-Check</option>
              <option value="B_CHECK">B-Check</option>
              <option value="UNSCHEDULED">Unscheduled</option>
              <option value="SAFETY_INSPECTION">Safety Inspection</option>
            </select>
          </div>
          <div class="col-md-9">
            <input
              v-model="maintForm.description"
              type="text"
              class="form-control form-control-sm"
              placeholder="Maintenance findings or inspection notes..."
              required
            />
          </div>
          <div class="col-md-3">
            <button type="submit" class="btn btn-outline-danger btn-sm w-100">Log</button>
          </div>
        </form>

        <div class="list-group list-group-flush small">
          <div
            v-for="m in maintenanceLogs.slice(0, 5)"
            :key="m.id"
            class="list-group-item px-0 py-2 d-flex justify-content-between align-items-start gap-2"
          >
            <div>
              <div>
                <strong>{{ m.airplane_registration }}</strong>
                <span class="badge text-bg-light border text-dark ms-1">{{ m.check_type }}</span>
                <span
                  class="badge ms-1"
                  :class="
                    m.status === 'COMPLETED'
                      ? 'text-bg-success'
                      : m.severity === 'AOG_CRITICAL'
                        ? 'text-bg-danger'
                        : 'text-bg-warning text-dark'
                  "
                >
                  {{ m.status }}
                </span>
              </div>
              <div class="text-muted">{{ m.description }}</div>
            </div>
            <button
              v-if="m.status !== 'COMPLETED'"
              type="button"
              class="btn btn-outline-success btn-sm"
              @click="completeLog(m.id)"
            >
              Complete
            </button>
          </div>
        </div>
      </div>
    </div>
  </div>
</template>

<script>
export default {
  name: "SupervisorFleetOpsPanel",
  props: {
    api: { type: Object, required: true },
    flights: { type: Array, default: () => [] },
    airplanes: { type: Array, default: () => [] },
  },
  emits: ["fleet-updated"],
  data() {
    return {
      crew: [],
      maintenanceLogs: [],
      selectedFlightId: "",
      selectedCrewId: "",
      flightCrew: null,
      crewError: "",
      crewNotice: "",
      maintError: "",
      maintNotice: "",
      maintForm: {
        airplane_id: "",
        check_type: "A_CHECK",
        severity: "ROUTINE",
        status: "IN_PROGRESS",
        description: "",
      },
    };
  },
  watch: {
    flights: {
      immediate: true,
      handler(list) {
        if (list.length && !this.selectedFlightId) {
          this.selectedFlightId = list[0].id;
          this.loadFlightCrew();
        }
      },
    },
    airplanes: {
      immediate: true,
      handler(list) {
        if (list.length && !this.maintForm.airplane_id) {
          this.maintForm.airplane_id = list[0].id;
        }
      },
    },
  },
  async mounted() {
    await this.loadOpsData();
  },
  methods: {
    async loadOpsData() {
      try {
        const [crew, logs] = await Promise.all([
          this.api.request("/staff/crew/"),
          this.api.request("/staff/maintenance/"),
        ]);
        this.crew = crew;
        this.maintenanceLogs = logs;
        if (crew.length && !this.selectedCrewId) {
          this.selectedCrewId = crew[0].id;
        }
        if (this.selectedFlightId) {
          await this.loadFlightCrew();
        }
      } catch (_err) {
        // Handled per action
      }
    },
    async loadFlightCrew() {
      if (!this.selectedFlightId) return;
      try {
        this.flightCrew = await this.api.request(`/staff/flights/${this.selectedFlightId}/crew/`);
      } catch (_err) {
        this.flightCrew = null;
      }
    },
    async assignCrew() {
      this.crewError = "";
      this.crewNotice = "";
      try {
        await this.api.request(`/staff/flights/${this.selectedFlightId}/crew/`, {
          method: "POST",
          body: { crew_member_id: this.selectedCrewId },
        });
        this.crewNotice = "Crew member assigned to flight.";
        await this.loadFlightCrew();
        this.$emit("fleet-updated");
      } catch (err) {
        this.crewError = err.message;
      }
    },
    async removeAssignment(assignmentId) {
      this.crewError = "";
      try {
        await this.api.request(`/staff/flights/${this.selectedFlightId}/crew/${assignmentId}/`, {
          method: "DELETE",
        });
        await this.loadFlightCrew();
        this.$emit("fleet-updated");
      } catch (err) {
        this.crewError = err.message;
      }
    },
    async logMaintenance() {
      this.maintError = "";
      this.maintNotice = "";
      try {
        await this.api.request("/staff/maintenance/", {
          method: "POST",
          body: this.maintForm,
        });
        this.maintNotice = "Maintenance log recorded and aircraft airworthiness updated.";
        this.maintForm.description = "";
        await this.loadOpsData();
        this.$emit("fleet-updated");
      } catch (err) {
        this.maintError = err.message;
      }
    },
    async completeLog(logId) {
      this.maintError = "";
      this.maintNotice = "";
      try {
        await this.api.request(`/staff/maintenance/${logId}/complete/`, { method: "POST" });
        this.maintNotice = "Maintenance completed; aircraft airworthiness synced.";
        await this.loadOpsData();
        this.$emit("fleet-updated");
      } catch (err) {
        this.maintError = err.message;
      }
    },
  },
};
</script>
